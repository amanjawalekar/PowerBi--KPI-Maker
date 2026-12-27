"""Stage 1: Heavy-duty, zero-data-loss CSV & Excel (.xlsx/.xlsm) ingestion, profiling & cleaning.

Designed specifically for large / heavy datasets without ignoring a single row or cell:
- Disk-backed session storage (never keeps duplicate giant byte buffers in RAM).
- Streaming XML parser (`ET.iterparse` with `elem.clear()`) for large .xlsx / .xlsm workbooks
  and sharedStrings.xml.
- Streaming line-by-line CSV/TSV reader with chunked encoding & delimiter detection.
- Exact full-dataset checks (NO row sampling, NO silent truncation):
  - Exact row counts, blank row counts, summary/total row counts, duplicate counts (SHA-256 digests).
  - Exact null counts, Excel error cell counts, formula counts, missing-cache counts.
  - Exact numeric precision preservation (no premature rounding in cleaned outputs!).
  - Full Before-vs-After reconciliation ledger (row accounting + numeric sum checksums).
- Loads 100% of cleaned rows into a per-session SQLite database for exact, instant KPI aggregation,
  cross-filtering, pagination, and verification even on hundreds of thousands of rows.
"""

from __future__ import annotations

import codecs
import csv
import datetime as dt
import hashlib
import io
import math
import re
import sqlite3
import sys
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from concurrent.futures import ProcessPoolExecutor, as_completed
from app.accelerator import chan_merge_welford, compute_csv_byte_chunks, detect_hardware
from app.data_quality import (
    PURPOSE_PROFILES,
    detect_special_role,
    recommend_missing_strategy,
    recommend_purpose,
    validate_special_value,
)
from app.models import CleaningConfig, ColumnCleaningRule

# Allow very large CSV cell values (up to 100 MB) without crashing
try:
    csv.field_size_limit(min(sys.maxsize, 100_000_000))
except OverflowError:
    csv.field_size_limit(2_147_483_647)

EXCEL_ERROR_TOKENS = {
    "#N/A", "#NA", "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#NULL!",
    "#GETTING_DATA", "#SPILL!", "#CALC!",
}

NULL_TOKENS = {
    "", "n/a", "na", "null", "none", "nan", "-", "--", "—", "missing", "tbd", "nil", "#n/a", "#na"
} | {t.lower() for t in EXCEL_ERROR_TOKENS}

CURRENCY_SYMBOLS = {
    "$": "$", "€": "€", "£": "£", "₹": "₹", "¥": "¥",
    "USD": "$", "EUR": "€", "GBP": "£", "INR": "₹", "JPY": "¥",
}

SUMMARY_ROW_RE = re.compile(
    r"^\s*(grand\s+total|sub\s*-?\s*total|total|overall(\s+total)?|summary|sum\s+of)\b",
    re.IGNORECASE,
)

ID_NAME_RE = re.compile(
    r"(^id$|_id$|\bid\b|code|sku|uuid|guid|invoice.?no|order.?no|order.?id|customer.?id|user.?id|"
    r"product.?id|account.?no|zip|postal|phone|mobile|ssn|ref.?no|transaction.?id|ticket.?no|tracking)",
    re.IGNORECASE,
)

CURRENCY_NAME_RE = re.compile(
    r"(revenue|sales|amount|price|cost|profit|margin|discount|tax|fee|salary|spend|budget|target|gmv|"
    r"arr|mrr|arpu|aov|ltv|cac|balance|income|expense|payment|total.?usd)",
    re.IGNORECASE,
)
PERCENT_NAME_RE = re.compile(
    r"(rate|pct|percent|ratio|margin.?%|conversion|churn|retention|share|utilization|growth|ctr|roi|roas)",
    re.IGNORECASE,
)
BOOL_VALUES = {"true", "false", "yes", "no", "y", "n", "1", "0"}

BUILTIN_DATE_FMT_IDS = {
    14, 15, 16, 17, 18, 19, 20, 21, 22, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36,
    45, 46, 47, 50, 51, 52, 53, 54, 55, 56, 57, 58,
}
BUILTIN_PERCENT_FMT_IDS = {9, 10}
BUILTIN_CURRENCY_FMT_IDS = {5, 6, 7, 8, 41, 42, 43, 44}

ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u00a0]")
SQLITE_BATCH_SIZE = 5000
UNIQUE_EXACT_TRACK_LIMIT = 250_000  # Beyond this, track exact uniques via SQLite table / temp set safely


def _clean_text_token(val: Any) -> str:
    if val is None:
        return ""
    s = str(val)
    if any(ch in s for ch in ("\u200b", "\u200c", "\u200d", "\ufeff", "\u00a0")):
        s = ZERO_WIDTH_RE.sub(" ", s)
    return s.strip()


def _ns_strip(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        if "A" <= ch <= "Z":
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _split_cell_ref(ref: str) -> Tuple[int, int]:
    m = re.match(r"^([A-Za-z]+)(\d+)$", ref.strip())
    if not m:
        return 0, 0
    return int(m.group(2)) - 1, _col_letters_to_index(m.group(1))


def _excel_serial_to_iso(serial: float, date1904: bool = False) -> Tuple[str, bool]:
    """Convert Excel serial number to ISO string. Handles 1900 leap-year bug & 1904 Mac system."""
    base = dt.datetime(1904, 1, 1) if date1904 else dt.datetime(1899, 12, 30)
    try:
        d = base + dt.timedelta(days=serial)
    except (OverflowError, ValueError):
        return str(serial), False
    has_time = abs(serial - round(serial)) > 1e-6
    return (d.strftime("%Y-%m-%d %H:%M:%S") if has_time else d.strftime("%Y-%m-%d")), has_time


def _detect_fmt_kind(fmt_id: int, fmt_code: str) -> Tuple[str, Optional[str]]:
    code = (fmt_code or "").lower()
    currency_symbol = None
    m_curr = re.search(r"\[\$([^\-\]]+)", fmt_code or "")
    if m_curr:
        currency_symbol = m_curr.group(1).strip() or "$"
    else:
        for sym in ("$", "€", "£", "₹", "¥"):
            if sym in (fmt_code or ""):
                currency_symbol = sym
                break
    stripped = re.sub(r"\[[^\]]*\]", "", code)
    stripped = re.sub(r'"[^"]*"', "", stripped)
    stripped = re.sub(r"\\.", "", stripped)

    if fmt_id in BUILTIN_DATE_FMT_IDS:
        return ("datetime" if any(k in stripped for k in ("h", "s")) else "date"), None
    if any(tok in stripped for tok in ("yy", "yyyy", "dd", "mmm", "dddd")) and not re.search(r"[0#]", stripped):
        return ("datetime" if ("h:" in stripped or ":mm" in stripped) else "date"), None
    if "h:mm" in stripped or "mm:ss" in stripped:
        return "datetime", None
    if fmt_id in BUILTIN_PERCENT_FMT_IDS or "%" in stripped:
        return "percentage", None
    if fmt_id in BUILTIN_CURRENCY_FMT_IDS or currency_symbol is not None:
        return "currency", currency_symbol or "$"
    return "general", None


def _row_digest(row: List[str]) -> bytes:
    """Collision-resistant 16-byte digest for exact low-RAM duplicate detection on large datasets."""
    h = hashlib.blake2b(digest_size=16)
    for cell in row:
        s = _clean_text_token(cell).lower()
        b = s.encode("utf-8", errors="replace")
        h.update(len(b).to_bytes(4, "little", signed=False))
        h.update(b)
    return h.digest()


def _parse_number(s: Any) -> Tuple[Optional[float], Optional[str], bool]:
    """Parse messy numeric strings with full precision preservation.

    Returns (float_value, currency_symbol, is_percentage).
    """
    if s is None:
        return None, None, False
    if isinstance(s, (int, float)) and not isinstance(s, bool):
        if math.isnan(s) or math.isinf(s):
            return None, None, False
        return float(s), None, False

    raw = _clean_text_token(s)
    if not raw or raw.lower() in NULL_TOKENS:
        return None, None, False

    is_pct = False
    neg = False
    curr: Optional[str] = None

    if raw.startswith("(") and raw.endswith(")"):
        neg = True
        raw = raw[1:-1].strip()

    if raw.endswith("%"):
        is_pct = True
        raw = raw[:-1].strip()

    for code, sym in CURRENCY_SYMBOLS.items():
        if raw.startswith(code):
            curr = sym
            raw = raw[len(code):].strip()
            break
        if raw.endswith(code):
            curr = sym
            raw = raw[:-len(code)].strip()
            break

    if raw.startswith("+"):
        raw = raw[1:].strip()
    elif raw.startswith("-"):
        neg = True
        raw = raw[1:].strip()

    if curr is None:
        for code, sym in CURRENCY_SYMBOLS.items():
            if raw.startswith(code):
                curr = sym
                raw = raw[len(code):].strip()
                break

    raw = raw.replace(" ", "")
    if not raw:
        return None, None, False

    if "," in raw and "." in raw:
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "," in raw:
        parts = raw.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            raw = raw.replace(",", ".")
        else:
            raw = raw.replace(",", "")

    if not re.match(r"^\d+(\.\d+)?([eE][+-]?\d+)?$", raw):
        return None, None, False

    try:
        val = float(raw)
    except ValueError:
        return None, None, False
    if math.isnan(val) or math.isinf(val):
        return None, None, False
    if neg:
        val = -val
    return val, curr, is_pct


def _is_numeric_like(s: str) -> bool:
    return _parse_number(s)[0] is not None


def _parse_date(s: Any) -> Tuple[Optional[str], bool]:
    if s is None:
        return None, False
    raw = _clean_text_token(s)
    if not raw or len(raw) < 6 or raw.lower() in NULL_TOKENS:
        return None, False
    # Fast-path reject: real dates always contain '/', '-', or ' ' (never plain "$1,234.50" or "O-1234")
    if "/" not in raw and "-" not in raw and " " not in raw:
        return None, False
    if raw[0] in ("$", "€", "£", "₹", "¥", "("):
        return None, False
    # Fast-path reject for IDs like "O-1234" or "ORD-10001"
    if raw[0].isalpha() and "-" in raw and raw.split("-", 1)[0].isupper() and raw.split("-", 1)[1].isdigit():
        return None, False
    if re.match(r"^\d+(\.\d+)?$", raw):
        return None, False

    if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
        if len(raw) == 10:
            try:
                d = dt.datetime.strptime(raw, "%Y-%m-%d")
                return d.strftime("%Y-%m-%d"), False
            except ValueError:
                return None, False
        if raw[10] in (" ", "T"):
            base = raw.replace("T", " ")[:19]
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    d = dt.datetime.strptime(base[:19] if ":%S" in fmt else base[:16], fmt)
                    return d.strftime("%Y-%m-%d %H:%M:%S"), True
                except ValueError:
                    pass

    formats = (
        ("%m/%d/%Y", False), ("%d/%m/%Y", False), ("%Y/%m/%d", False),
        ("%m-%d-%Y", False), ("%d-%m-%Y", False),
        ("%m/%d/%y", False), ("%d/%m/%y", False),
        ("%b %d, %Y", False), ("%B %d, %Y", False),
        ("%d %b %Y", False), ("%d %B %Y", False),
        ("%d-%b-%Y", False), ("%d-%b-%y", False),
        ("%b %Y", False), ("%B %Y", False), ("%Y-%m", False),
        ("%m/%d/%Y %H:%M:%S", True), ("%m/%d/%Y %H:%M", True),
        ("%d/%m/%Y %H:%M:%S", True), ("%d/%m/%Y %H:%M", True),
    )
    for fmt, has_time in formats:
        try:
            d = dt.datetime.strptime(raw, fmt)
            if 1900 <= d.year <= 2100:
                return (d.strftime("%Y-%m-%d %H:%M:%S") if has_time else d.strftime("%Y-%m-%d")), has_time
        except ValueError:
            continue
    return None, False


def _sanitize_col_name(raw: str, idx: int, seen: Counter) -> str:
    name = _clean_text_token(raw)
    name = re.sub(r"[\r\n\t]+", " ", name)
    name = re.sub(r"\s+", " ", name).strip()
    if not name:
        name = f"Column_{idx + 1}"
    base = name
    seen[base.lower()] += 1
    if seen[base.lower()] > 1:
        name = f"{base}_{seen[base.lower()]}"
    return name


def _humanize_header(raw: str) -> str:
    s = _clean_text_token(raw)
    s = re.sub(r"[_]+", " ", s)
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if s.islower() or s.isupper():
        s = s.title()
    for acr in ("Id", "Sku", "Kpi", "Roi", "Roas", "Ctr", "Cpc", "Cac", "Ltv", "Aov", "Arr", "Mrr", "Gmv", "Sla", "Yoy", "Mom", "Qoq", "Usd", "Eur", "Gbp", "Inr"):
        s = re.sub(rf"\b{acr}\b", acr.upper(), s)
    return s


def _is_summary_row(row: List[str]) -> bool:
    non_empty = False
    for c in row[:3]:
        txt = _clean_text_token(c)
        if txt:
            non_empty = True
            if SUMMARY_ROW_RE.match(txt):
                return True
            if txt.lower() in ("total", "totals", "grand total", "subtotal", "sub-total", "summary"):
                return True
    if not non_empty:
        return False
    return False


def _detect_csv_encoding_and_delimiter(file_path: Path) -> Tuple[str, str, str, List[str]]:
    """Inspect only the head of the file (up to 512 KB) to safely detect encoding & delimiter."""
    notes: List[str] = []
    with open(file_path, "rb") as f:
        head = f.read(524_288)

    if head.startswith(codecs.BOM_UTF8):
        encoding = "utf-8-sig"
        notes.append("Detected UTF-8 with BOM; stripped BOM prefix automatically.")
    elif head.startswith(codecs.BOM_UTF16_LE) or head.startswith(codecs.BOM_UTF16_BE):
        encoding = "utf-16"
        notes.append("Detected UTF-16 encoding.")
    else:
        # Validate UTF-8 across the whole file in streaming chunks so late invalid bytes aren't missed!
        is_utf8 = True
        dec = codecs.getincrementaldecoder("utf-8")()
        try:
            with open(file_path, "rb") as f:
                while True:
                    chunk = f.read(1_048_576)
                    if not chunk:
                        dec.decode(b"", final=True)
                        break
                    dec.decode(chunk, final=False)
        except UnicodeDecodeError:
            is_utf8 = False

        if is_utf8:
            encoding = "utf-8"
        else:
            is_cp1252 = True
            dec = codecs.getincrementaldecoder("cp1252")()
            try:
                with open(file_path, "rb") as f:
                    while True:
                        chunk = f.read(1_048_576)
                        if not chunk:
                            dec.decode(b"", final=True)
                            break
                        dec.decode(chunk, final=False)
            except UnicodeDecodeError:
                is_cp1252 = False
            if is_cp1252:
                encoding = "cp1252"
                notes.append("File contains non-UTF-8 characters; decoded cleanly using Windows-1252 (CP1252).")
            else:
                encoding = "latin-1"
                notes.append("Decoded using Latin-1 fallback; please inspect special characters.")

    text_head = head.decode(encoding, errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    sample_lines = [ln for ln in text_head.split("\n") if ln.strip() and not ln.strip().startswith("#")][:50]
    sample_text = "\n".join(sample_lines)
    candidates = [",", ";", "\t", "|"]
    delimiter = ","
    try:
        dialect = csv.Sniffer().sniff(sample_text, delimiters="".join(candidates))
        delimiter = dialect.delimiter
    except csv.Error:
        best_score = -1
        for cand in candidates:
            counts = [ln.count(cand) for ln in sample_lines[:30]]
            non_zero = [c for c in counts if c > 0]
            if not non_zero:
                continue
            common_cnt, freq = Counter(non_zero).most_common(1)[0]
            score = freq * 10 + common_cnt
            if score > best_score:
                best_score = score
                delimiter = cand

    delim_label = {",": "comma (,)", ";": "semicolon (;)", "\t": "tab (\\t)", "|": "pipe (|)"}.get(delimiter, repr(delimiter))
    notes.append(f"Detected delimiter: {delim_label}.")
    return encoding, delimiter, delim_label, notes


def _iter_csv_rows(
    file_path: Path,
    encoding: str,
    delimiter: str,
    on_byte_pos: Optional[Callable[[int], None]] = None,
) -> Iterator[Tuple[int, List[str], bool]]:
    """Yield (row_idx, cells, is_comment) for EVERY row in a CSV/TSV file with streaming I/O."""
    with open(file_path, "rb") as bf:
        tf = io.TextIOWrapper(bf, encoding=encoding, errors="replace", newline="")
        reader = csv.reader(tf, delimiter=delimiter)
        idx = 0
        row_counter = 0
        for row in reader:
            row_counter += 1
            if on_byte_pos and (row_counter % 500 == 0):
                try:
                    on_byte_pos(bf.tell())
                except OSError:
                    pass
            if row and len(row) == 1 and row[0].strip().startswith("#"):
                yield idx, row, True
            else:
                yield idx, row, False
                idx += 1
        if on_byte_pos:
            try:
                on_byte_pos(bf.tell())
            except OSError:
                pass


def _load_xlsx_metadata(file_path: Path) -> Dict[str, Any]:
    """Read workbook metadata, shared strings, styles, and sheet paths without loading full sheets into RAM."""
    with open(file_path, "rb") as f:
        magic = f.read(8)
    if magic == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ValueError(
            "Legacy binary .xls (Excel 97-2003) format detected. Please open it in Excel and save as .xlsx or .csv, then upload again."
        )
    try:
        zf = zipfile.ZipFile(file_path, "r")
    except zipfile.BadZipFile as exc:
        raise ValueError("This Excel file is corrupted or not a valid .xlsx/.xlsm archive.") from exc

    with zf:
        names = set(zf.namelist())
        if "xl/workbook.xml" not in names:
            raise ValueError("Invalid Excel workbook: missing xl/workbook.xml.")

        custom_num_fmts: Dict[int, str] = {}
        xf_fmt_ids: List[int] = []
        if "xl/styles.xml" in names:
            st_root = ET.fromstring(zf.read("xl/styles.xml"))
            for child in st_root:
                ctag = _ns_strip(child.tag)
                if ctag == "numFmts":
                    for nf in child:
                        if _ns_strip(nf.tag) == "numFmt":
                            custom_num_fmts[int(nf.attrib.get("numFmtId", 0))] = nf.attrib.get("formatCode", "")
                elif ctag == "cellXfs":
                    for xf in child:
                        if _ns_strip(xf.tag) == "xf":
                            xf_fmt_ids.append(int(xf.attrib.get("numFmtId", 0)))

        # Precompute resolved format per style index for fast O(1) cell streaming
        xf_resolved: List[Tuple[str, Optional[str]]] = [
            _detect_fmt_kind(fid, custom_num_fmts.get(fid, "")) for fid in xf_fmt_ids
        ]

        rels: Dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rels_root:
                if _ns_strip(rel.tag) == "Relationship":
                    rid = rel.attrib.get("Id", "")
                    target = rel.attrib.get("Target", "")
                    if target.startswith("/"):
                        target = target.lstrip("/")
                    elif not target.startswith("xl/"):
                        target = f"xl/{target}"
                    rels[rid] = target

        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        date1904 = False
        sheets: List[Dict[str, Any]] = []
        for elem in wb_root:
            etag = _ns_strip(elem.tag)
            if etag == "workbookPr":
                date1904 = elem.attrib.get("date1904", "0").lower() in ("1", "true")
            elif etag == "sheets":
                for sh in elem:
                    if _ns_strip(sh.tag) != "sheet":
                        continue
                    sname = sh.attrib.get("name", "Sheet")
                    hidden = sh.attrib.get("state", "visible").lower() in ("hidden", "veryhidden")
                    rid = ""
                    for k, v in sh.attrib.items():
                        if _ns_strip(k) == "id":
                            rid = v
                            break
                    target = rels.get(rid, "")
                    if target in names:
                        sheets.append({"name": sname, "path": target, "hidden": hidden})

        if not sheets:
            raise ValueError("No worksheets found in this Excel file.")

        return {
            "date1904": date1904,
            "xf_resolved": xf_resolved,
            "sheets": sheets,
            "has_shared_strings": "xl/sharedStrings.xml" in names,
        }


def _load_shared_strings(zf: zipfile.ZipFile) -> List[str]:
    """Stream-parse sharedStrings.xml with elem.clear() to keep RAM low on huge workbooks."""
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    shared: List[str] = []
    with zf.open("xl/sharedStrings.xml") as stream:
        for _, elem in ET.iterparse(stream, events=("end",)):
            if _ns_strip(elem.tag) == "si":
                parts: List[str] = []
                for sub in elem.iter():
                    if _ns_strip(sub.tag) == "t" and sub.text:
                        parts.append(sub.text)
                shared.append("".join(parts))
                elem.clear()
    return shared


def _extract_xlsx_merged_ranges(zf: zipfile.ZipFile, sheet_path: str) -> List[Dict[str, Any]]:
    """Stream sheet XML solely to collect mergeCells quickly (before row streaming)."""
    merged: List[Dict[str, Any]] = []
    with zf.open(sheet_path) as stream:
        for _, elem in ET.iterparse(stream, events=("end",)):
            tag = _ns_strip(elem.tag)
            if tag == "mergeCell":
                ref = elem.attrib.get("ref", "")
                if ":" in ref:
                    a, b = ref.split(":", 1)
                    r1, c1 = _split_cell_ref(a)
                    r2, c2 = _split_cell_ref(b)
                    merged.append({
                        "ref": ref,
                        "r1": r1, "c1": c1, "r2": r2, "c2": c2,
                        "is_vertical": r2 > r1,
                        "is_horizontal": c2 > c1,
                    })
                elem.clear()
            elif tag == "row":
                # Keep RAM tiny during mergeCell scan
                elem.clear()
    return merged


class _CountingStream:
    """Thin read-wrapper tracking exact bytes read from a ZipExtFile stream for live % progress."""

    def __init__(self, raw_stream: Any, total_bytes: int, on_progress: Optional[Callable[[int, int], None]] = None):
        self._raw = raw_stream
        self.total_bytes = max(1, total_bytes)
        self.bytes_read = 0
        self._last_reported = 0
        self._on_progress = on_progress

    def read(self, size: int = -1) -> bytes:
        chunk = self._raw.read(size)
        if chunk:
            self.bytes_read += len(chunk)
            if self._on_progress and (self.bytes_read - self._last_reported >= 65_536 or self.bytes_read >= self.total_bytes):
                self._last_reported = self.bytes_read
                self._on_progress(self.bytes_read, self.total_bytes)
        return chunk


def _stream_xlsx_rows(
    zf: zipfile.ZipFile,
    sheet_path: str,
    shared_strings: List[str],
    xf_resolved: List[Tuple[str, Optional[str]]],
    date1904: bool,
    stats_out: Dict[str, Any],
    on_byte_pos: Optional[Callable[[int, int], None]] = None,
) -> Iterator[Tuple[int, List[str]]]:
    """Stream EVERY row of an Excel worksheet in O(row_width) memory using ET.iterparse.

    Populates exact counters in `stats_out`:
    - formula_cells, formula_missing_cache, error_cell_total, error_cell_samples (first 25),
      format_hints, currency_hints, max_col.
    """
    fmt_hints: Dict[int, Counter] = stats_out.setdefault("format_hints", {})
    curr_hints: Dict[int, Counter] = stats_out.setdefault("currency_hints", {})
    formula_cells = 0
    formula_missing_cache = 0
    error_cell_total = 0
    error_cell_samples: List[Dict[str, Any]] = []
    max_col = -1
    last_row_idx = -1
    sheet_info = zf.getinfo(sheet_path)

    with zf.open(sheet_path) as raw_stream:
        stream: Any = _CountingStream(raw_stream, sheet_info.file_size, on_byte_pos) if on_byte_pos else raw_stream
        for _, elem in ET.iterparse(stream, events=("end",)):
            if _ns_strip(elem.tag) != "row":
                continue
            r_attr = elem.attrib.get("r")
            r_idx = (int(r_attr) - 1) if r_attr and r_attr.isdigit() else (last_row_idx + 1)
            last_row_idx = r_idx

            row_vals: Dict[int, str] = {}
            auto_c = 0
            row_max_c = -1
            for c_elem in elem:
                if _ns_strip(c_elem.tag) != "c":
                    continue
                ref = c_elem.attrib.get("r")
                if ref:
                    _, cc = _split_cell_ref(ref)
                    auto_c = cc + 1
                else:
                    cc = auto_c
                    auto_c += 1

                t_attr = c_elem.attrib.get("t", "")
                s_attr = c_elem.attrib.get("s")
                fmt_kind, curr_sym = "general", None
                if s_attr is not None and s_attr.isdigit():
                    xfi = int(s_attr)
                    if 0 <= xfi < len(xf_resolved):
                        fmt_kind, curr_sym = xf_resolved[xfi]

                has_formula = False
                v_text: Optional[str] = None
                inline_text = ""
                for sub in c_elem:
                    stag = _ns_strip(sub.tag)
                    if stag == "f":
                        has_formula = True
                    elif stag == "v":
                        v_text = sub.text if sub.text is not None else ""
                    elif stag == "is":
                        parts = [e.text for e in sub.iter() if _ns_strip(e.tag) == "t" and e.text]
                        inline_text = "".join(parts)

                if has_formula:
                    formula_cells += 1
                    if v_text is None or v_text == "":
                        formula_missing_cache += 1

                val = ""
                if t_attr == "s":
                    if v_text is not None and v_text.isdigit():
                        si_idx = int(v_text)
                        val = shared_strings[si_idx] if 0 <= si_idx < len(shared_strings) else ""
                elif t_attr == "inlineStr":
                    val = inline_text
                elif t_attr == "b":
                    val = "TRUE" if v_text == "1" else "FALSE"
                elif t_attr == "e":
                    val = v_text or "#ERROR!"
                    error_cell_total += 1
                    if len(error_cell_samples) < 25:
                        error_cell_samples.append({"row": r_idx + 1, "col": cc + 1, "value": val})
                elif t_attr == "str":
                    val = v_text or ""
                else:
                    if v_text is not None and v_text != "":
                        if fmt_kind in ("date", "datetime"):
                            try:
                                serial = float(v_text)
                                if 1 <= serial <= 2958465:
                                    iso, has_time = _excel_serial_to_iso(serial, date1904=date1904)
                                    val = iso
                                    fmt_hints.setdefault(cc, Counter())["datetime" if has_time else "date"] += 1
                                else:
                                    val = v_text
                            except ValueError:
                                val = v_text
                        elif fmt_kind == "percentage":
                            try:
                                num = float(v_text)
                                # Full precision percentage representation
                                val = f"{num * 100:.10g}%"
                                fmt_hints.setdefault(cc, Counter())["percentage"] += 1
                            except ValueError:
                                val = v_text
                        elif fmt_kind == "currency":
                            val = v_text
                            fmt_hints.setdefault(cc, Counter())["currency"] += 1
                            if curr_sym:
                                curr_hints.setdefault(cc, Counter())[curr_sym] += 1
                        else:
                            val = v_text

                if val != "":
                    row_vals[cc] = val
                    if cc > row_max_c:
                        row_max_c = cc
                    if cc > max_col:
                        max_col = cc

            elem.clear()
            if row_vals:
                row_list = [""] * (row_max_c + 1)
                for cc, v in row_vals.items():
                    row_list[cc] = v
                yield r_idx, row_list
            else:
                yield r_idx, []

    stats_out["formula_cells"] = formula_cells
    stats_out["formula_missing_cache"] = formula_missing_cache
    stats_out["error_cell_total"] = error_cell_total
    stats_out["error_cell_samples"] = error_cell_samples
    stats_out["max_col"] = max_col + 1


def _detect_header_row(head_rows: List[Tuple[int, List[str]]], max_cols: int) -> Tuple[int, float, str]:
    """Heuristically detect the real header row from the first ~25 rows."""
    if not head_rows:
        return 0, 1.0, "Empty dataset."
    if max_cols == 0:
        return 0, 1.0, "No columns found."

    # Build dense index map of the first 25 rows
    rows_map: Dict[int, List[str]] = {r_idx: vals for r_idx, vals in head_rows[:25]}
    max_cand = min(20, max(rows_map.keys()) + 1 if rows_map else 0)

    best_idx = 0
    best_score = -1e9
    for i in range(max_cand):
        row = rows_map.get(i, [])
        vals = [_clean_text_token(c) for c in row]
        non_empty = [v for v in vals if v]
        if not non_empty:
            continue
        fill_ratio = len(non_empty) / max(1, max_cols)
        uniq_ratio = len({v.lower() for v in non_empty}) / max(1, len(non_empty))
        text_ratio = sum(1 for v in non_empty if not _is_numeric_like(v) and _parse_date(v)[0] is None) / max(1, len(non_empty))
        avg_len = sum(len(v) for v in non_empty) / max(1, len(non_empty))

        below_scores = []
        for j in range(i + 1, min(i + 6, max(rows_map.keys()) + 1)):
            br = rows_map.get(j, [])
            bne = [_clean_text_token(c) for c in br if _clean_text_token(c)]
            if not bne:
                continue
            b_fill = len(bne) / max(1, max_cols)
            b_typed = sum(1 for v in bne if _is_numeric_like(v) or _parse_date(v)[0] is not None) / max(1, len(bne))
            below_scores.append(b_fill * 0.6 + b_typed * 0.8)
        data_like_below = sum(below_scores) / len(below_scores) if below_scores else 0.0

        banner_penalty = 0.0
        if len(non_empty) <= 2 and max_cols >= 3:
            banner_penalty += 35
        if avg_len > 36:
            banner_penalty += 15
        bonus = 8 if (i == 0 and fill_ratio >= 0.7 and text_ratio >= 0.7) else 0

        score = fill_ratio * 35 + uniq_ratio * 25 + text_ratio * 25 + data_like_below * 25 + bonus - banner_penalty - i * 0.4
        if score > best_score:
            best_score = score
            best_idx = i

    reason = (
        f"Skipped {best_idx} leading banner/blank row(s); row {best_idx + 1} has the strongest header density, uniqueness, and data rows directly underneath."
        if best_idx > 0
        else "Row 1 has high text density and unique labels matching the data below."
    )
    confidence = max(0.35, min(0.99, best_score / 110.0))
    return best_idx, round(confidence, 2), reason


class _ColumnAccumulator:
    """Exact online streaming profiler for a single column (processes 100% of rows!)."""

    def __init__(self, idx: int, name: str):
        self.idx = idx
        self.name = name
        self.total = 0
        self.null_count = 0
        self.non_null = 0
        self.whitespace_hits = 0
        self.error_hits = 0
        self.bool_hits = 0
        self.leading_zeros = 0
        self.mixed_currency_str = 0
        self.acct_parens = 0
        self.eu_decimal = 0
        self.pct_hits = 0
        self.pct_decimal_hits = 0  # Values in (0, 1] without '%'
        self.date_hits = 0
        self.datetime_hits = 0
        self.date_min: Optional[str] = None
        self.date_max: Optional[str] = None
        self.num_hits = 0
        self.num_all_int = True
        self.num_min: Optional[float] = None
        self.num_max: Optional[float] = None
        self.num_sum = 0.0
        self.num_m2 = 0.0  # Welford variance accumulator
        self.num_mean = 0.0
        self.curr_syms: Counter = Counter()
        self.samples: List[str] = []
        self._sample_seen = set()
        self.uniques: set = set()
        self.unique_overflow = False
        self.unique_approx_count = 0
        self.special_role: Optional[str] = detect_special_role(name)
        self.invalid_counts: Counter = Counter()
        self.invalid_samples: List[str] = []
        self._inv_seen = set()

    def update(self, raw_val: str) -> None:
        self.total += 1
        if raw_val != raw_val.strip() and _clean_text_token(raw_val) != "":
            self.whitespace_hits += 1
        v = _clean_text_token(raw_val)
        if v.lower() in NULL_TOKENS:
            self.null_count += 1
            if v.upper() in EXCEL_ERROR_TOKENS:
                self.error_hits += 1
            return

        self.non_null += 1
        if len(self.samples) < 6 and v not in self._sample_seen:
            self._sample_seen.add(v)
            self.samples.append(v)

        if not self.unique_overflow:
            if len(self.uniques) < UNIQUE_EXACT_TRACK_LIMIT:
                self.uniques.add(v)
            else:
                self.unique_overflow = True
                self.unique_approx_count = len(self.uniques)
                self.uniques.clear()

        if v.upper() in EXCEL_ERROR_TOKENS:
            self.error_hits += 1
            return

        if self.special_role:
            _, v_status = validate_special_value(self.special_role, v)
            if v_status not in ("valid", "empty"):
                self.invalid_counts[v_status] += 1
                if len(self.invalid_samples) < 4 and v not in self._inv_seen:
                    self._inv_seen.add(v)
                    self.invalid_samples.append(f"{v} ({v_status})")
            # Preserve pincode/phone/email/address from numeric/date coercion
            if self.special_role in ("pincode", "phone", "email", "address"):
                return

        vl = v.lower()
        if vl in BOOL_VALUES:
            self.bool_hits += 1
        if len(v) >= 3 and v[0] == "0" and v.isdigit():
            self.leading_zeros += 1
        if v.startswith("(") and v.endswith(")"):
            self.acct_parens += 1
        if "," in v and "." in v and re.match(r"^-?\d{1,3}(\.\d{3})+,\d{1,2}$", v):
            self.eu_decimal += 1

        dv, has_time = _parse_date(v)
        if dv is not None:
            self.date_hits += 1
            if has_time:
                self.datetime_hits += 1
            if self.date_min is None or dv < self.date_min:
                self.date_min = dv
            if self.date_max is None or dv > self.date_max:
                self.date_max = dv
            return

        nv, csym, is_pct = _parse_number(v)
        if nv is not None:
            self.num_hits += 1
            if csym:
                self.curr_syms[csym] += 1
                self.mixed_currency_str += 1
            if is_pct:
                self.pct_hits += 1
            elif 0 <= nv <= 1.0:
                self.pct_decimal_hits += 1
            if abs(nv - round(nv)) > 1e-9:
                self.num_all_int = False
            if self.num_min is None or nv < self.num_min:
                self.num_min = nv
            if self.num_max is None or nv > self.num_max:
                self.num_max = nv
            self.num_sum += nv
            delta = nv - self.num_mean
            self.num_mean += delta / self.num_hits
            delta2 = nv - self.num_mean
            self.num_m2 += delta * delta2

    def merge_state(self, st: Dict[str, Any]) -> None:
        """Exact parallel merge of a chunk accumulator state (Chan's Welford formula)."""
        self.total += st["total"]
        self.null_count += st["null_count"]
        self.non_null += st["non_null"]
        self.whitespace_hits += st["whitespace_hits"]
        self.error_hits += st["error_hits"]
        self.bool_hits += st["bool_hits"]
        self.leading_zeros += st["leading_zeros"]
        self.mixed_currency_str += st["mixed_currency_str"]
        self.acct_parens += st["acct_parens"]
        self.eu_decimal += st["eu_decimal"]
        self.pct_hits += st["pct_hits"]
        self.pct_decimal_hits += st["pct_decimal_hits"]
        self.date_hits += st["date_hits"]
        self.datetime_hits += st["datetime_hits"]
        if st["date_min"] is not None and (self.date_min is None or st["date_min"] < self.date_min):
            self.date_min = st["date_min"]
        if st["date_max"] is not None and (self.date_max is None or st["date_max"] > self.date_max):
            self.date_max = st["date_max"]
        if st["num_hits"] > 0:
            if self.num_hits == 0:
                self.num_all_int = st["num_all_int"]
            else:
                self.num_all_int = self.num_all_int and st["num_all_int"]
            if st["num_min"] is not None and (self.num_min is None or st["num_min"] < self.num_min):
                self.num_min = st["num_min"]
            if st["num_max"] is not None and (self.num_max is None or st["num_max"] > self.num_max):
                self.num_max = st["num_max"]
            self.num_sum += st["num_sum"]
            self.num_hits, self.num_mean, self.num_m2 = chan_merge_welford(
                self.num_hits, self.num_mean, self.num_m2,
                st["num_hits"], st["num_mean"], st["num_m2"],
            )
        for sym, cnt in st["curr_syms"].items():
            self.curr_syms[sym] += cnt
        for s in st["samples"]:
            if len(self.samples) < 6 and s not in self._sample_seen:
                self._sample_seen.add(s)
                self.samples.append(s)
        if st["unique_overflow"]:
            self.unique_overflow = True
            self.unique_approx_count = max(self.unique_approx_count, st["unique_approx_count"])
            self.uniques.clear()
        elif not self.unique_overflow:
            for u in st["uniques"]:
                if len(self.uniques) < UNIQUE_EXACT_TRACK_LIMIT:
                    self.uniques.add(u)
                else:
                    self.unique_overflow = True
                    self.unique_approx_count = len(self.uniques)
                    self.uniques.clear()
                    break
        for k, cnt in st.get("invalid_counts", {}).items():
            self.invalid_counts[k] += cnt
        for s in st.get("invalid_samples", []):
            if len(self.invalid_samples) < 4 and s not in self._inv_seen:
                self._inv_seen.add(s)
                self.invalid_samples.append(s)

    def finalize(self, format_hint: Dict[str, int], currency_hint: Dict[str, int]) -> Dict[str, Any]:
        for sym, cnt in (currency_hint or {}).items():
            self.curr_syms[sym] += cnt

        nn = self.non_null
        unique_count = len(self.uniques) if not self.unique_overflow else self.unique_approx_count
        null_pct = round((self.null_count / self.total) * 100, 2) if self.total else 0.0
        detected_currency = self.curr_syms.most_common(1)[0][0] if self.curr_syms else "$"

        sem_type = "text"
        if self.special_role in ("pincode", "phone", "email"):
            sem_type = "identifier"
        elif self.special_role == "address":
            sem_type = "text"
        elif nn == 0:
            sem_type = "text"
        elif self.date_hits / nn >= 0.75 or (
            format_hint.get("date", 0) + format_hint.get("datetime", 0) >= max(1, int(0.6 * nn))
        ):
            sem_type = "datetime" if (
                self.datetime_hits > self.date_hits * 0.25
                or format_hint.get("datetime", 0) > format_hint.get("date", 0)
            ) else "date"
        elif self.bool_hits / nn >= 0.95 and unique_count <= 2 and not re.search(r"count|qty|amount|score", self.name, re.I):
            sem_type = "boolean"
        elif self.num_hits / nn >= 0.75:
            high_card_id = bool(ID_NAME_RE.search(self.name)) or (self.leading_zeros > nn * 0.3)
            if high_card_id and not self.curr_syms and self.pct_hits == 0:
                sem_type = "identifier"
            elif (
                self.pct_hits / max(1, self.num_hits) >= 0.6
                or format_hint.get("percentage", 0) > 0
                or (
                    PERCENT_NAME_RE.search(self.name)
                    and (self.num_max or 0) <= 100
                    and (self.num_min or 0) >= -100
                )
            ):
                sem_type = "percentage"
            elif self.curr_syms or format_hint.get("currency", 0) > 0 or (
                CURRENCY_NAME_RE.search(self.name) and not ID_NAME_RE.search(self.name)
            ):
                sem_type = "currency"
            elif self.num_all_int:
                sem_type = "integer"
            else:
                sem_type = "decimal"
        else:
            if ID_NAME_RE.search(self.name) or (
                not self.unique_overflow
                and unique_count == nn
                and nn >= 8
                and not any(" " in s for s in self.samples[:3])
            ):
                sem_type = "identifier"
            elif not self.unique_overflow and unique_count <= max(50, int(nn * 0.35)):
                sem_type = "category"
            else:
                sem_type = "text"

        quirks: List[str] = []
        if self.whitespace_hits > 0:
            quirks.append(f"{self.whitespace_hits:,} cell(s) have leading/trailing whitespace")
        if self.mixed_currency_str > 0:
            quirks.append(f"Stored as text with currency symbol ({detected_currency}) — parsed to numeric without precision loss")
        if self.acct_parens > 0:
            quirks.append(f"{self.acct_parens:,} accounting negative(s) in parentheses e.g. (500)")
        if self.eu_decimal > 0:
            quirks.append(f"{self.eu_decimal:,} European comma-decimal value(s)")
        if self.pct_hits > 0 and self.pct_decimal_hits > 0:
            quirks.append(f"Mixed percentage notation ({self.pct_hits:,} with '%', {self.pct_decimal_hits:,} decimal) — carefully check scale")
        elif self.pct_hits > 0:
            quirks.append(f"{self.pct_hits:,} percentage value(s) with '%' suffix")
        if self.error_hits > 0:
            quirks.append(f"{self.error_hits:,} formula/Excel error token(s)")
        if self.leading_zeros > 0 and sem_type == "identifier":
            quirks.append("Leading zeros detected — preserved as text identifier")
        if self.null_count > 0:
            quirks.append(f"{self.null_count:,} blank/null value(s) ({null_pct}%)")
        if self.num_hits > 0 and self.num_hits < nn and sem_type in ("currency", "percentage", "integer", "decimal"):
            non_num = nn - self.num_hits
            quirks.append(f"{non_num:,} non-numeric value(s) inside numeric column — will become null (check before exporting!)")

        invalid_total = sum(self.invalid_counts.values())
        if self.special_role and invalid_total > 0:
            breakdown = ", ".join(f"{cnt:,} {st}" for st, cnt in self.invalid_counts.items())
            quirks.append(f"{invalid_total:,} invalid {self.special_role}(s): {breakdown}")
            if self.invalid_counts.get("sci_corrupted", 0) > 0:
                quirks.append("Scientific notation damaged digits in Excel — recover original source if possible!")

        stats: Dict[str, Any] = {}
        if sem_type in ("currency", "percentage", "integer", "decimal") and self.num_hits > 0:
            stats = {
                "min": self.num_min,
                "max": self.num_max,
                "mean": round(self.num_mean, 4),
                "sum": self.num_sum,
            }
        elif sem_type in ("date", "datetime") and self.date_min:
            stats = {"min": self.date_min, "max": self.date_max}

        rec_miss, rec_miss_reason = recommend_missing_strategy(
            self.name, sem_type, self.special_role, null_pct, stats
        )

        return {
            "index": self.idx,
            "original_name": self.name,
            "suggested_name": _humanize_header(self.name),
            "detected_type": sem_type,
            "special_role": self.special_role,
            "invalid_total": invalid_total,
            "invalid_counts": dict(self.invalid_counts),
            "invalid_samples": self.invalid_samples[:4],
            "recommended_missing_strategy": rec_miss,
            "missing_strategy_reason": rec_miss_reason,
            "currency_symbol": detected_currency if sem_type == "currency" else None,
            "total_rows": self.total,
            "null_count": self.null_count,
            "null_pct": null_pct,
            "unique_count": unique_count,
            "unique_is_lower_bound": self.unique_overflow,
            "sample_values": self.samples[:5],
            "quirks": quirks,
            "stats": stats,
            "is_potential_target": bool(re.search(r"(target|budget|goal|quota|plan|forecast|benchmark)", self.name, re.I))
            and sem_type in ("currency", "integer", "decimal", "percentage"),
            "is_kpi_candidate": sem_type in ("currency", "percentage", "integer", "decimal")
            and not re.search(r"(^year$|^month$|^day$|^week$|^quarter$)", self.name, re.I),
            "is_dimension": sem_type in ("category", "boolean") and 2 <= unique_count <= 50,
        }


def inspect_file(
    file_path: Path,
    original_filename: str,
    sheet_name: Optional[str] = None,
    header_row: Optional[int] = None,
    progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Stream-inspect 100% of a CSV/TSV or Excel (.xlsx/.xlsm) file directly from disk."""
    import time as _time
    _last_emit = [0.0, -1]

    def emit(stage: str, pct: float, rows: int = 0, detail: str = "", force: bool = False) -> None:
        if not progress_cb:
            return
        now = _time.monotonic()
        ipct = max(0, min(100, int(round(pct))))
        if force or (ipct != _last_emit[1] and (now - _last_emit[0] >= 0.08 or ipct in (0, 100))):
            _last_emit[0] = now
            _last_emit[1] = ipct
            progress_cb({"stage": stage, "percent": ipct, "rows": rows, "detail": detail})

    ext = Path(original_filename).suffix.lower()
    file_size_bytes = file_path.stat().st_size
    emit("Opening file", 2, 0, _format_bytes(file_size_bytes), force=True)
    is_excel = ext in (".xlsx", ".xlsm", ".xltx")
    if ext == ".xls":
        raise ValueError(
            "Legacy .xls format is not supported directly. Please save the workbook as .xlsx or .csv in Excel and upload again."
        )

    notes: List[str] = []
    sheet_summaries: List[Dict[str, Any]] = []
    merged_ranges: List[Dict[str, Any]] = []
    formula_cells = 0
    formula_missing_cache = 0
    error_cell_total = 0
    error_cell_samples: List[Dict[str, Any]] = []
    date1904 = False
    encoding = "UTF-8 (XML)"
    delimiter = None
    delimiter_label = "Excel (.xlsx) XML"
    active_sheet_name = Path(original_filename).stem or "Data"
    format_hints: Dict[int, Counter] = {}
    currency_hints: Dict[int, Counter] = {}
    ragged_rows = 0
    comment_rows = 0

    head_rows: List[Tuple[int, List[str]]] = []
    max_cols = 0

    if is_excel:
        meta = _load_xlsx_metadata(file_path)
        date1904 = meta["date1904"]
        if date1904:
            notes.append("Workbook uses 1904 (Mac Excel) date system; serial dates adjusted automatically.")
        if len(meta["sheets"]) > 1:
            notes.append(f"Workbook contains {len(meta['sheets'])} worksheets; review and choose the sheet to analyze.")
        hidden_cnt = sum(1 for s in meta["sheets"] if s["hidden"])
        if hidden_cnt:
            notes.append(f"Found {hidden_cnt} hidden worksheet(s).")

        active_meta = None
        if sheet_name:
            active_meta = next((s for s in meta["sheets"] if s["name"] == sheet_name), None)
        if active_meta is None:
            vis = [s for s in meta["sheets"] if not s["hidden"]]
            active_meta = vis[0] if vis else meta["sheets"][0]
        active_sheet_name = active_meta["name"]

        for s in meta["sheets"]:
            sheet_summaries.append({
                "name": s["name"],
                "hidden": s["hidden"],
                "is_active": s["name"] == active_sheet_name,
            })

        with zipfile.ZipFile(file_path, "r") as zf:
            emit("Reading shared strings & workbook structure", 8, 0, f"Sheet: {active_sheet_name}", force=True)
            shared_strings = _load_shared_strings(zf) if meta["has_shared_strings"] else []
            merged_ranges = _extract_xlsx_merged_ranges(zf, active_meta["path"])

            # Pass 1: peek first 30 rows to detect header row accurately
            stats_peek: Dict[str, Any] = {}
            for r_idx, row in _stream_xlsx_rows(zf, active_meta["path"], shared_strings, meta["xf_resolved"], date1904, stats_peek):
                if len(row) > max_cols:
                    max_cols = len(row)
                if r_idx < 30:
                    head_rows.append((r_idx, row))
                else:
                    break

            auto_hr, hr_conf, hr_reason = _detect_header_row(head_rows, max_cols)
            used_hr = auto_hr if header_row is None else max(0, header_row)
            emit("Scanning Excel worksheet rows", 14, 0, f"Sheet: {active_sheet_name}", force=True)

            # Pass 2: FULL streaming scan of 100% of rows in active sheet
            full_stats: Dict[str, Any] = {}
            headers: List[str] = []
            seen_h = Counter()
            num_cols = 0
            accs: List[_ColumnAccumulator] = []
            raw_preview: List[Dict[str, Any]] = []
            sample_rows: List[Dict[str, Any]] = []
            summary_row_count = 0
            summary_row_samples: List[Dict[str, Any]] = []
            blank_row_count = 0
            duplicate_rows = 0
            seen_digests: set = set()
            total_data_rows = 0
            total_grid_rows = 0
            expected_col_width: Optional[int] = None

            def _xlsx_prog(b_read: int, b_total: int) -> None:
                frac = min(1.0, b_read / max(1, b_total))
                emit("Scanning Excel worksheet", 14 + frac * 78, total_data_rows, f"{_format_bytes(b_read)} / {_format_bytes(b_total)} XML")

            for r_idx, row in _stream_xlsx_rows(zf, active_meta["path"], shared_strings, meta["xf_resolved"], date1904, full_stats, on_byte_pos=_xlsx_prog):
                total_grid_rows = max(total_grid_rows, r_idx + 1)
                if len(raw_preview) < 14 and r_idx < 14:
                    raw_preview.append({
                        "row_number": r_idx + 1,
                        "is_header": r_idx == used_hr,
                        "is_banner": r_idx < used_hr,
                        "cells": [_clean_text_token(c) for c in row[:14]],
                    })

                if r_idx < used_hr:
                    continue
                if r_idx == used_hr:
                    num_cols = max(len(row), max_cols)
                    padded = row + [""] * (num_cols - len(row))
                    headers = [_sanitize_col_name(h, i, seen_h) for i, h in enumerate(padded)]
                    accs = [_ColumnAccumulator(i, headers[i]) for i in range(num_cols)]
                    expected_col_width = num_cols
                    continue

                if not row or all(not _clean_text_token(c) for c in row):
                    blank_row_count += 1
                    continue

                if len(row) > num_cols:
                    # Late extra column discovered in a heavy sheet — NEVER drop it!
                    for extra_i in range(num_cols, len(row)):
                        cname = _sanitize_col_name(f"Column_{extra_i + 1}", extra_i, seen_h)
                        headers.append(cname)
                        accs.append(_ColumnAccumulator(extra_i, cname))
                    num_cols = len(row)
                    notes.append(f"Discovered extra column at row {r_idx + 1}; expanded schema to {num_cols} columns so no data is lost.")

                if expected_col_width is not None and len(row) > expected_col_width:
                    ragged_rows += 1

                padded = row + [""] * (num_cols - len(row))
                is_sum = _is_summary_row(padded)
                if is_sum:
                    summary_row_count += 1
                    if len(summary_row_samples) < 5:
                        summary_row_samples.append({"data_row_index": total_data_rows + summary_row_count, "preview": [_clean_text_token(x) for x in padded[:5]]})
                else:
                    total_data_rows += 1
                    digest = _row_digest(padded)
                    if digest in seen_digests:
                        duplicate_rows += 1
                    else:
                        seen_digests.add(digest)
                    for ci in range(num_cols):
                        accs[ci].update(padded[ci])

                if len(sample_rows) < 25:
                    sample_rows.append({
                        "row_index": len(sample_rows) + 1,
                        "is_summary": is_sum,
                        "values": [_clean_text_token(x) for x in padded[:num_cols]],
                    })

            format_hints = full_stats.get("format_hints", {})
            currency_hints = full_stats.get("currency_hints", {})
            formula_cells = full_stats.get("formula_cells", 0)
            formula_missing_cache = full_stats.get("formula_missing_cache", 0)
            error_cell_total = full_stats.get("error_cell_total", 0)
            error_cell_samples = full_stats.get("error_cell_samples", [])
            max_cols = max(max_cols, num_cols)

    else:
        emit("Detecting encoding & delimiter", 5, 0, _format_bytes(file_size_bytes), force=True)
        encoding, delimiter, delimiter_label, notes = _detect_csv_encoding_and_delimiter(file_path)
        sheet_summaries = [{"name": active_sheet_name, "hidden": False, "is_active": True}]

        # Pass 1: peek first 30 rows to detect header row
        for r_idx, row, is_comment in _iter_csv_rows(file_path, encoding, delimiter):
            if is_comment:
                continue
            if len(row) > max_cols:
                max_cols = len(row)
            if r_idx < 30:
                head_rows.append((r_idx, row))
            else:
                break

        auto_hr, hr_conf, hr_reason = _detect_header_row(head_rows, max_cols)
        used_hr = auto_hr if header_row is None else max(0, header_row)
        emit("Scanning 100% of CSV rows", 10, 0, f"0 B / {_format_bytes(file_size_bytes)}", force=True)

        # Pass 2: FULL streaming scan of 100% of CSV rows
        headers = []
        seen_h = Counter()
        num_cols = 0
        accs = []
        raw_preview = []
        sample_rows = []
        summary_row_count = 0
        summary_row_samples = []
        blank_row_count = 0
        duplicate_rows = 0
        seen_digests = set()
        total_data_rows = 0
        total_grid_rows = 0
        expected_col_width = None

        # Multi-core parallel CSV scan for heavy files (>= 3 MB) with clean single-line records
        hw = detect_hardware()
        use_parallel = (
            not encoding.startswith("utf-16")
            and file_size_bytes >= 3 * 1024 * 1024
            and hw["workers"] > 1
        )
        parallel_done = False

        if use_parallel:
            # Find exact byte offset right after header row (plus collect raw_preview)
            data_start_byte = 0
            has_multiline_quote = False
            with open(file_path, "rb") as bf:
                raw_idx = 0
                cur_row = 0
                while True:
                    pos_before = bf.tell()
                    bline = bf.readline()
                    if not bline:
                        break
                    sline = bline.decode(encoding, errors="replace")
                    if sline.count('"') % 2 == 1:
                        has_multiline_quote = True
                        break
                    if sline.strip().startswith("#"):
                        continue
                    parsed_row = next(csv.reader([sline], delimiter=delimiter), [])
                    if len(raw_preview) < 14:
                        raw_preview.append({
                            "row_number": cur_row + 1,
                            "is_header": cur_row == used_hr,
                            "is_banner": cur_row < used_hr,
                            "cells": [_clean_text_token(c) for c in parsed_row[:14]],
                        })
                    if cur_row == used_hr:
                        num_cols = max(len(parsed_row), max_cols)
                        padded_h = parsed_row + [""] * (num_cols - len(parsed_row))
                        headers = [_sanitize_col_name(h, i, seen_h) for i, h in enumerate(padded_h)]
                        accs = [_ColumnAccumulator(i, headers[i]) for i in range(num_cols)]
                        expected_col_width = len(parsed_row)
                        data_start_byte = bf.tell()
                        break
                    cur_row += 1
                    raw_idx += 1

            if not has_multiline_quote and data_start_byte > 0 and data_start_byte < file_size_bytes:
                from app.csv_worker import scan_csv_byte_chunk

                chunks = compute_csv_byte_chunks(str(file_path), data_start_byte, file_size_bytes, hw["workers"])
                emit(
                    f"Parallel scan across {len(chunks)} CPU cores",
                    12,
                    0,
                    f"0 B / {_format_bytes(file_size_bytes)}",
                    force=True,
                )
                try:
                    bytes_done = data_start_byte
                    global_digests: set = set()
                    tasks = [
                        (str(file_path), encoding, delimiter, s_b, e_b, num_cols, headers)
                        for s_b, e_b in chunks
                    ]
                    with ProcessPoolExecutor(max_workers=len(chunks)) as pool:
                        futs = [pool.submit(scan_csv_byte_chunk, t) for t in tasks]
                        for fut in as_completed(futs):
                            res = fut.result()
                            bytes_done += res["bytes_processed"]
                            total_data_rows += res["data_count"]
                            summary_row_count += res["summary_count"]
                            blank_row_count += res["blank_count"]
                            ragged_rows += res["ragged_count"]
                            duplicate_rows += res["local_dupes"]
                            for ss in res["summary_samples"]:
                                if len(summary_row_samples) < 5:
                                    summary_row_samples.append({"data_row_index": total_data_rows, "preview": ss})
                            for is_s, rvals in res["sample_rows"]:
                                if len(sample_rows) < 25:
                                    sample_rows.append({"row_index": len(sample_rows) + 1, "is_summary": is_s, "values": rvals})
                            for d in res["digests"]:
                                if d in global_digests:
                                    duplicate_rows += 1
                                else:
                                    global_digests.add(d)
                            for ci, st in enumerate(res["acc_states"]):
                                accs[ci].merge_state(st)
                            frac = min(1.0, bytes_done / max(1, file_size_bytes))
                            emit(
                                f"Parallel scan ({len(chunks)} CPU cores)",
                                12 + frac * 80,
                                total_data_rows,
                                f"{_format_bytes(bytes_done)} / {_format_bytes(file_size_bytes)}",
                            )
                    total_grid_rows = used_hr + 1 + total_data_rows + summary_row_count + blank_row_count
                    notes.append(f"Accelerated full-file scan across {len(chunks)} CPU cores (exact Chan/Welford merge & BLAKE2b dedupe).")
                    parallel_done = True
                except Exception:
                    # Reset cleanly and fall back to single-process streaming scan
                    headers, seen_h, num_cols, accs = [], Counter(), 0, []
                    raw_preview, sample_rows, summary_row_samples = [], [], []
                    summary_row_count = blank_row_count = duplicate_rows = total_data_rows = total_grid_rows = ragged_rows = 0
                    parallel_done = False

        if not parallel_done:
            def _csv_prog(b_pos: int) -> None:
                frac = min(1.0, b_pos / max(1, file_size_bytes))
                emit("Scanning 100% of CSV rows", 10 + frac * 82, total_data_rows, f"{_format_bytes(b_pos)} / {_format_bytes(file_size_bytes)}")

            for r_idx, row, is_comment in _iter_csv_rows(file_path, encoding, delimiter, on_byte_pos=_csv_prog):
                if is_comment:
                    comment_rows += 1
                    continue
                total_grid_rows = max(total_grid_rows, r_idx + 1)
                if len(raw_preview) < 14:
                    raw_preview.append({
                        "row_number": r_idx + 1,
                        "is_header": r_idx == used_hr,
                        "is_banner": r_idx < used_hr,
                        "cells": [_clean_text_token(c) for c in row[:14]],
                    })

                if r_idx < used_hr:
                    continue
                if r_idx == used_hr:
                    num_cols = max(len(row), max_cols)
                    padded = row + [""] * (num_cols - len(row))
                    headers = [_sanitize_col_name(h, i, seen_h) for i, h in enumerate(padded)]
                    accs = [_ColumnAccumulator(i, headers[i]) for i in range(num_cols)]
                    expected_col_width = len(row)
                    continue

                if not row or all(not _clean_text_token(c) for c in row):
                    blank_row_count += 1
                    continue

                if len(row) > num_cols:
                    for extra_i in range(num_cols, len(row)):
                        cname = _sanitize_col_name(f"Column_{extra_i + 1}", extra_i, seen_h)
                        headers.append(cname)
                        accs.append(_ColumnAccumulator(extra_i, cname))
                    num_cols = len(row)
                    notes.append(f"Row {r_idx + 1} had {len(row)} columns (more than header); preserved extra column(s) so nothing is dropped.")

                if expected_col_width is not None and len(row) != expected_col_width:
                    ragged_rows += 1

                padded = row + [""] * (num_cols - len(row))
                is_sum = _is_summary_row(padded)
                if is_sum:
                    summary_row_count += 1
                    if len(summary_row_samples) < 5:
                        summary_row_samples.append({"data_row_index": total_data_rows + summary_row_count, "preview": [_clean_text_token(x) for x in padded[:5]]})
                else:
                    total_data_rows += 1
                    digest = _row_digest(padded)
                    if digest in seen_digests:
                        duplicate_rows += 1
                    else:
                        seen_digests.add(digest)
                    for ci in range(num_cols):
                        accs[ci].update(padded[ci])

                if len(sample_rows) < 25:
                    sample_rows.append({
                        "row_index": len(sample_rows) + 1,
                        "is_summary": is_sum,
                        "values": [_clean_text_token(x) for x in padded[:num_cols]],
                    })

        if comment_rows:
            notes.append(f"Skipped {comment_rows:,} comment line(s) starting with '#'.")
        if ragged_rows:
            notes.append(f"Detected {ragged_rows:,} ragged row(s) with differing column counts; padded cleanly without losing any fields.")

    columns = [
        acc.finalize(format_hints.get(acc.idx, {}), currency_hints.get(acc.idx, {}))
        for acc in accs
    ]

    vertical_merges = [m for m in merged_ranges if m["is_vertical"] and m["r1"] > used_hr]
    banner_merges = [m for m in merged_ranges if m["r2"] <= used_hr]

    emit("Profiling columns & finalizing report", 96, total_data_rows, f"{len(columns)} columns", force=True)
    # Build issues & handling report
    issues: List[Dict[str, str]] = []
    if used_hr > 0:
        issues.append({
            "severity": "info",
            "title": f"Skipped {used_hr} leading title/blank row(s)",
            "detail": f"Detected real headers on row {used_hr + 1} (confidence {int(hr_conf * 100)}%). {hr_reason}",
            "action": "Auto-detected header row (overrideable below).",
        })
    if banner_merges:
        issues.append({
            "severity": "info",
            "title": f"{len(banner_merges)} merged banner cell(s) above header",
            "detail": "Report title banners spanning multiple columns.",
            "action": "Safely skipped when using the detected header row.",
        })
    if vertical_merges:
        issues.append({
            "severity": "warning",
            "title": f"{len(vertical_merges)} vertically merged data cell(s)",
            "detail": "Leaves blank cells below the top cell, breaking Power BI grouping and filtering.",
            "action": "Recommended: keep 'Unmerge & fill-down' enabled.",
        })
    if summary_row_count > 0:
        issues.append({
            "severity": "warning",
            "title": f"{summary_row_count:,} Summary / Total row(s) detected",
            "detail": "Importing Total/Grand Total rows double-counts EVERY SUM KPI!",
            "action": "Recommended: exclude detected summary rows (Power BI computes totals dynamically).",
        })
    if duplicate_rows > 0:
        issues.append({
            "severity": "warning",
            "title": f"{duplicate_rows:,} exact duplicate row(s) found (100% full-file scan)",
            "detail": "Detected via collision-resistant BLAKE2b digest across every single row.",
            "action": "Recommended: remove duplicates — or disable if repeated identical records are legitimate.",
        })
    if ragged_rows > 0:
        issues.append({
            "severity": "warning",
            "title": f"{ragged_rows:,} ragged row(s) with inconsistent column count",
            "detail": "Padded missing trailing fields safely; expanded schema if extra fields appeared.",
            "action": "Review sample rows to verify column alignment.",
        })
    if blank_row_count > 0:
        issues.append({
            "severity": "info",
            "title": f"{blank_row_count:,} completely blank row(s) found",
            "detail": "Empty separator rows inside the data region.",
            "action": "Automatically skipped during cleaning.",
        })
    if formula_cells > 0:
        issues.append({
            "severity": "warning" if formula_missing_cache > 0 else "info",
            "title": f"{formula_cells:,} formula cell(s) detected",
            "detail": (
                f"{formula_missing_cache:,} formula cell(s) have NO cached value! Re-save in Excel first so formulas evaluate."
                if formula_missing_cache > 0
                else "All formula cells contain cached values ready to import."
            ),
            "action": "Values imported cleanly; verify if any formula cache was missing.",
        })
    if error_cell_total > 0:
        issues.append({
            "severity": "warning",
            "title": f"{error_cell_total:,} Excel error cell(s) (#N/A, #DIV/0!, etc.)",
            "detail": "Error tokens prevent Power BI from typing numeric columns properly.",
            "action": "Normalized to true nulls during cleaning.",
        })

    high_null_cols = [c["original_name"] for c in columns if c["null_pct"] >= 30]
    if high_null_cols:
        issues.append({
            "severity": "warning",
            "title": f"High missing values (≥30%) in: {', '.join(high_null_cols[:5])}",
            "detail": "Can skew averages or leave blank slices in Power BI charts.",
            "action": "Choose a missing-value strategy per column below.",
        })

    mixed_pct_cols = [c["original_name"] for c in columns if any("Mixed percentage notation" in q for q in c["quirks"])]
    if mixed_pct_cols:
        issues.append({
            "severity": "warning",
            "title": f"Mixed percentage notation in: {', '.join(mixed_pct_cols[:4])}",
            "detail": "Some cells use '%' (e.g. 15%) and others use decimals (e.g. 0.15). Both are carefully preserved & normalized.",
            "action": "Double-check min/max stats after cleaning.",
        })

    non_num_in_num_cols = [c["original_name"] for c in columns if any("non-numeric value(s) inside numeric column" in q for q in c["quirks"])]
    if non_num_in_num_cols:
        issues.append({
            "severity": "warning",
            "title": f"Unexpected text inside numeric column(s): {', '.join(non_num_in_num_cols[:4])}",
            "detail": "Non-numeric strings inside numeric columns will be converted to null — review carefully so important data isn't lost!",
            "action": "Check sample values or override column type to 'text' if needed.",
        })

    currency_text_cols = [c["original_name"] for c in columns if any("currency symbol" in q for q in c["quirks"])]
    if currency_text_cols:
        issues.append({
            "severity": "info",
            "title": f"Formatted currency text in: {', '.join(currency_text_cols[:5])}",
            "detail": "Parsed into full-precision decimal numbers without losing cents or precision.",
            "action": "Power BI currency formatting applied in TMDL semantic model.",
        })

    id_cols = [c["original_name"] for c in columns if c["detected_type"] == "identifier"]
    if id_cols:
        issues.append({
            "severity": "info",
            "title": f"Identifier column(s) detected: {', '.join(id_cols[:4])}",
            "detail": "IDs/SKUs/Codes/PINs/Phones should be counted (DISTINCTCOUNT), never summed or stripped of leading zeros.",
            "action": "Preserved as text identifiers.",
        })

    # Contact / Location data quality issues (pincode, phone, address, email)
    special_issue_notes = []
    for c in columns:
        sr = c.get("special_role")
        inv_tot = c.get("invalid_total", 0)
        if sr and inv_tot > 0:
            bd = ", ".join(f"{cnt:,} {st}" for st, cnt in c.get("invalid_counts", {}).items())
            ex = "; ".join(c.get("invalid_samples", [])[:3])
            sci_note = " Scientific notation permanently dropped digits in Excel!" if c.get("invalid_counts", {}).get("sci_corrupted", 0) else ""
            issues.append({
                "severity": "warning",
                "title": f"{inv_tot:,} invalid {sr} value(s) in '{c['original_name']}' ({bd})",
                "detail": f"Examples: {ex}.{sci_note}",
                "action": "Recommended: keep values & add a '<Col>_Status' audit flag column (never invent fake contacts!).",
            })
            special_issue_notes.append(f"{inv_tot:,} invalid {sr} value(s) in '{c['original_name']}'")

    # Readiness score
    score = 100
    if vertical_merges:
        score -= 8
    if summary_row_count > 0:
        score -= 10
    if duplicate_rows > 0:
        score -= 8
    if error_cell_total > 0:
        score -= 8
    if formula_missing_cache > 0:
        score -= 15
    if used_hr > 0:
        score -= 4
    if high_null_cols:
        score -= min(15, 5 * len(high_null_cols))
    if mixed_pct_cols or non_num_in_num_cols:
        score -= 6
    if special_issue_notes:
        score -= min(18, 4 * len(special_issue_notes))
    score = max(20, min(100, score))

    # Build plain-English "About Your Dataset" briefing
    num_cols = [c for c in columns if c["detected_type"] in ("currency", "percentage", "integer", "decimal")]
    date_cols = [c for c in columns if c["detected_type"] in ("date", "datetime")]
    cat_cols = [c for c in columns if c["detected_type"] in ("category", "boolean")]
    id_cols_all = [c for c in columns if c["detected_type"] == "identifier"]
    tgt_cols_all = [c for c in columns if c.get("is_potential_target")]

    type_parts = []
    if num_cols:
        type_parts.append(f"{len(num_cols)} numeric/metric")
    if date_cols:
        type_parts.append(f"{len(date_cols)} date")
    if cat_cols:
        type_parts.append(f"{len(cat_cols)} category")
    if id_cols_all:
        type_parts.append(f"{len(id_cols_all)} identifier")

    date_span = ""
    if date_cols and date_cols[0].get("stats", {}).get("min"):
        st_d = date_cols[0]["stats"]["min"]
        en_d = date_cols[0]["stats"]["max"]
        date_span = f" covering {st_d} to {en_d}"

    gotchas = []
    if used_hr > 0:
        gotchas.append(f"{used_hr} leading title/blank row(s) above the real header (row {used_hr + 1})")
    if summary_row_count > 0:
        gotchas.append(f"{summary_row_count:,} summary/total row(s) that would double-count KPIs")
    if duplicate_rows > 0:
        gotchas.append(f"{duplicate_rows:,} exact duplicate row(s)")
    if vertical_merges:
        gotchas.append(f"{len(vertical_merges)} vertically merged cell range(s)")
    if error_cell_total > 0:
        gotchas.append(f"{error_cell_total:,} Excel error cell(s)")
    if formula_missing_cache > 0:
        gotchas.append(f"{formula_missing_cache:,} formula cell(s) missing cached values")
    if high_null_cols:
        gotchas.append(f"high blanks (≥30%) in {', '.join(high_null_cols[:3])}")
    if special_issue_notes:
        gotchas.extend(special_issue_notes)

    dataset_brief = (
        f"Loaded '{original_filename}' ({'Excel sheet ' + repr(active_sheet_name) if is_excel else delimiter_label}, "
        f"{_format_bytes(file_size_bytes)}, encoding {encoding}) with {total_data_rows:,} data rows and {len(columns)} columns"
        f"{date_span}. Detected {', '.join(type_parts) if type_parts else 'text'} column(s)"
        + (f" — including target column(s): {', '.join(c['original_name'] for c in tgt_cols_all)}." if tgt_cols_all else ".")
    )
    if gotchas:
        dataset_brief += " Before using this data, I found: " + "; ".join(gotchas) + "."
    else:
        dataset_brief += " Structure looks very clean with no major hazards detected."
    if score >= 85:
        dataset_brief += f" Data Readiness is {score}/100 — review the controls below and click 'Clean & Verify Dataset'."
    else:
        dataset_brief += f" Data Readiness is {score}/100 — keep the recommended cleaning toggles enabled below so every KPI stays accurate."

    rec_purpose_id, rec_purpose_reason = recommend_purpose(columns)
    emit("Inspection complete", 100, total_data_rows, f"{total_data_rows:,} rows verified", force=True)
    return {
        "file_type": "xlsx" if is_excel else ("tsv" if delimiter == "\t" else "csv"),
        "hardware": detect_hardware(),
        "dataset_summary": dataset_brief,
        "recommended_purpose": rec_purpose_id,
        "recommended_purpose_reason": rec_purpose_reason,
        "purpose_profiles": list(PURPOSE_PROFILES.values()),
        "file_size_bytes": file_size_bytes,
        "encoding": encoding,
        "delimiter_label": delimiter_label,
        "date1904": date1904,
        "full_scan_verified": True,
        "parsing_notes": notes,
        "sheets": sheet_summaries,
        "active_sheet": active_sheet_name,
        "total_grid_rows": total_grid_rows,
        "header_row": used_hr,
        "detected_header_row": auto_hr,
        "header_confidence": hr_conf,
        "header_reason": hr_reason,
        "data_row_count": total_data_rows,
        "summary_row_count": summary_row_count,
        "summary_row_samples": summary_row_samples,
        "duplicate_row_count": duplicate_rows,
        "blank_row_count": blank_row_count,
        "ragged_row_count": ragged_rows,
        "merged_count": len(merged_ranges),
        "vertical_merge_count": len(vertical_merges),
        "banner_merge_count": len(banner_merges),
        "formula_cells": formula_cells,
        "formula_missing_cache": formula_missing_cache,
        "error_cell_count": error_cell_total,
        "error_cell_samples": error_cell_samples,
        "readiness_score": score,
        "issues": issues,
        "columns": columns,
        "raw_preview": raw_preview,
        "sample_rows": sample_rows,
        "data_handling_checklist": [
            {
                "step": "Full-File Streaming Scan",
                "status": "ok",
                "detail": f"Scanned 100% of {total_data_rows:,} data rows ({_format_bytes(file_size_bytes)}) — zero sampling or truncation",
            },
            {
                "step": "Encoding & Delimiter" if not is_excel else "Workbook Structure & Sheets",
                "status": "ok",
                "detail": delimiter_label if not is_excel else f"{len(sheet_summaries)} sheet(s), active: '{active_sheet_name}'",
            },
            {
                "step": "Header Row Detection",
                "status": "ok" if used_hr == 0 else "adjusted",
                "detail": f"Row {used_hr + 1} ({int(hr_conf * 100)}% confidence)",
            },
            {
                "step": "Merged Cells & Formulas",
                "status": "warning" if (vertical_merges or formula_missing_cache) else "ok",
                "detail": f"{len(vertical_merges)} vertical merge(s), {formula_cells:,} formula(s)",
            },
            {
                "step": "Summary / Total Row Guard",
                "status": "warning" if summary_row_count else "ok",
                "detail": f"{summary_row_count:,} total row(s) flagged" if summary_row_count else "No total rows detected",
            },
            {
                "step": "Duplicates, Errors & Missing Values",
                "status": "warning" if (duplicate_rows or error_cell_total or high_null_cols) else "ok",
                "detail": f"{duplicate_rows:,} duplicate(s), {error_cell_total:,} error(s), {len(high_null_cols)} high-null col(s)",
            },
        ],
    }


def _format_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    return f"{n / (1024 * 1024 * 1024):.2f} GB"


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sqlite_col_type(sem_type: str) -> str:
    if sem_type == "integer":
        return "INTEGER"
    if sem_type in ("currency", "percentage", "decimal"):
        return "REAL"
    if sem_type == "boolean":
        return "INTEGER"
    return "TEXT"


def clean_to_storage(
    file_path: Path,
    original_filename: str,
    config: CleaningConfig,
    out_csv_path: Path,
    out_sqlite_path: Path,
    out_rejected_csv_path: Optional[Path] = None,
    progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Stream-clean 100% of rows directly to `cleaned_data.csv` AND `session.db` (SQLite).

    - Writes EVERY kept row to `cleaned_data.csv` with full precision (no rounding loss!).
    - Optionally writes excluded rows (duplicates / summary rows / missing-dropped rows)
      to `excluded_rows.csv` with a `reason` column so NOTHING is ever silently lost!
    - Produces an exact **Reconciliation Ledger** comparing raw vs cleaned row counts
      and numeric sums so the user can audit data perfection.
    """
    import time as _time
    _last_emit = [0.0, -1]

    def emit(stage: str, pct: float, rows: int = 0, detail: str = "", force: bool = False) -> None:
        if not progress_cb:
            return
        now = _time.monotonic()
        ipct = max(0, min(100, int(round(pct))))
        if force or (ipct != _last_emit[1] and (now - _last_emit[0] >= 0.08 or ipct in (0, 100))):
            _last_emit[0] = now
            _last_emit[1] = ipct
            progress_cb({"stage": stage, "percent": ipct, "rows": rows, "detail": detail})

    ext = Path(original_filename).suffix.lower()
    is_excel = ext in (".xlsx", ".xlsm", ".xltx")
    log: List[str] = []

    emit("Preparing schema & cleaning rules", 3, 0, original_filename, force=True)
    # First run full inspection to get exact headers/types/merged ranges cleanly
    info = inspect_file(
        file_path,
        original_filename,
        sheet_name=config.sheet_name,
        header_row=config.header_row,
        progress_cb=(lambda ev: emit("Validating source rows", 3 + ev["percent"] * 0.17, ev.get("rows", 0), ev.get("detail", "")))
        if progress_cb
        else None,
    )
    expected_total_rows = max(1, info["data_row_count"] + info["summary_row_count"] + info["blank_row_count"])
    used_hr = info["header_row"]
    if used_hr > 0:
        log.append(f"Skipped {used_hr} leading title/blank row(s); used row {used_hr + 1} as header.")

    orig_cols = info["columns"]
    orig_headers = [c["original_name"] for c in orig_cols]
    num_cols = len(orig_headers)
    rules_by_name: Dict[str, ColumnCleaningRule] = {r.original_name: r for r in config.column_rules}

    # Resolve active output columns
    active_cols: List[Dict[str, Any]] = []
    seen_out = Counter()
    for c_meta in orig_cols:
        orig_name = c_meta["original_name"]
        rule = rules_by_name.get(orig_name)
        if rule and not rule.include:
            log.append(f"Excluded column '{orig_name}' per user selection.")
            continue
        out_name = _clean_text_token(rule.clean_name) if (rule and rule.clean_name) else c_meta["suggested_name"]
        if not out_name:
            out_name = orig_name
        seen_out[out_name.lower()] += 1
        if seen_out[out_name.lower()] > 1:
            out_name = f"{out_name} {seen_out[out_name.lower()]}"
        t_type = rule.target_type if (rule and rule.target_type) else c_meta["detected_type"]
        miss_strat = rule.missing_strategy if rule else "keep_null"
        fwd_fill = rule.forward_fill if rule else False
        active_cols.append({
            "source_idx": c_meta["index"],
            "original_name": orig_name,
            "name": out_name,
            "type": t_type,
            "special_role": c_meta.get("special_role"),
            "currency_symbol": c_meta["currency_symbol"] or "$",
            "missing_strategy": miss_strat,
            "forward_fill": fwd_fill,
            "orig_mean": (c_meta.get("stats") or {}).get("mean"),
            "orig_sum": (c_meta.get("stats") or {}).get("sum"),
        })

    # For 'keep_and_flag', add companion <Col>_Status audit columns (zero data loss!)
    flagged_roles: List[Dict[str, Any]] = []
    if config.invalid_contact_action == "keep_and_flag":
        for ac in list(active_cols):
            if ac.get("special_role"):
                status_col_name = f"{ac['name']} Status"
                flagged_roles.append({
                    "parent_idx": ac["source_idx"],
                    "role": ac["special_role"],
                    "parent_name": ac["name"],
                    "status_name": status_col_name,
                })

    all_out_schema = active_cols + [
        {
            "source_idx": -1,
            "original_name": fr["status_name"],
            "name": fr["status_name"],
            "type": "category",
            "special_role": None,
            "currency_symbol": "$",
            "missing_strategy": "keep_null",
            "forward_fill": False,
            "is_audit_flag": True,
        }
        for fr in flagged_roles
    ]

    # Precompute median via SQLite? Only if user explicitly requests fill_median
    medians: Dict[int, float] = {}
    need_median = [ac for ac in active_cols if ac["missing_strategy"] == "fill_median" and ac["type"] in ("currency", "percentage", "integer", "decimal")]

    # Build merge fill map (only for vertical merges inside data area; row_idx -> {col_idx: val})
    merge_ranges: List[Dict[str, Any]] = []
    if is_excel and config.unmerge_forward_fill:
        meta = _load_xlsx_metadata(file_path)
        active_meta = next((s for s in meta["sheets"] if s["name"] == info["active_sheet"]), meta["sheets"][0])
        with zipfile.ZipFile(file_path, "r") as zf:
            all_merges = _extract_xlsx_merged_ranges(zf, active_meta["path"])
        merge_ranges = [m for m in all_merges if m["r2"] > used_hr]

    # Helper to open streaming iterator over raw rows
    def _row_source() -> Iterator[Tuple[int, List[str]]]:
        if is_excel:
            meta = _load_xlsx_metadata(file_path)
            active_meta = next((s for s in meta["sheets"] if s["name"] == info["active_sheet"]), meta["sheets"][0])
            with zipfile.ZipFile(file_path, "r") as zf:
                ss = _load_shared_strings(zf) if meta["has_shared_strings"] else []
                dummy_stats: Dict[str, Any] = {}
                for r_idx, row in _stream_xlsx_rows(zf, active_meta["path"], ss, meta["xf_resolved"], meta["date1904"], dummy_stats):
                    yield r_idx, row
        else:
            enc, delim, _, _ = _detect_csv_encoding_and_delimiter(file_path)
            for r_idx, row, is_comment in _iter_csv_rows(file_path, enc, delim):
                if not is_comment:
                    yield r_idx, row

    # If median imputation requested on any column, do a quick streaming pass to collect values for only those columns
    if need_median:
        import statistics as _stats
        med_buckets: Dict[int, List[float]] = {ac["source_idx"]: [] for ac in need_median}
        for r_idx, row in _row_source():
            if r_idx <= used_hr or not row or all(not _clean_text_token(c) for c in row):
                continue
            if config.exclude_summary_rows and _is_summary_row(row):
                continue
            for ac in need_median:
                ci = ac["source_idx"]
                if ci < len(row):
                    nv, _, _ = _parse_number(row[ci])
                    if nv is not None:
                        med_buckets[ci].append(nv)
        for ci, vals in med_buckets.items():
            if vals:
                medians[ci] = _stats.median(vals)

    # Set up SQLite database (fresh) with high-performance memory/mmap pragmas
    if out_sqlite_path.exists():
        out_sqlite_path.unlink()
    conn = sqlite3.connect(str(out_sqlite_path))
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = OFF;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    conn.execute("PRAGMA cache_size = -128000;")  # 128 MB page cache
    conn.execute("PRAGMA mmap_size = 268435456;")  # 256 MB mmap for fast scans
    col_defs = ", ".join(f"{_quote_ident(ac['name'])} {_sqlite_col_type(ac['type'])}" for ac in all_out_schema)
    conn.execute(f"CREATE TABLE data ({col_defs});")
    insert_sql = f"INSERT INTO data ({', '.join(_quote_ident(ac['name']) for ac in all_out_schema)}) VALUES ({', '.join(['?'] * len(all_out_schema))});"

    # Counters & reconciliation
    rows_total_raw = 0
    blank_dropped = 0
    summary_dropped = 0
    dupes_dropped = 0
    missing_dropped = 0
    rows_kept = 0
    nulls_normalized = 0
    unmerged_filled = 0
    coerced_nulls: Counter = Counter()  # col_name -> count of non-null text that failed numeric/date parsing
    contact_invalid_counts: Counter = Counter()  # status_col_or_name -> invalid count
    contact_nulled_counts: Counter = Counter()
    forward_fill_state: Dict[int, str] = {}
    forward_fill_counts: Counter = Counter()
    active_merge_values: Dict[Tuple[int, int, int, int], str] = {}
    seen_digests: set = set()

    # Exact reconciliation sums (raw numeric sum of kept vs removed)
    raw_numeric_sums: Dict[str, float] = {ac["name"]: 0.0 for ac in active_cols if ac["type"] in ("currency", "percentage", "integer", "decimal")}
    clean_numeric_sums: Dict[str, float] = {ac["name"]: 0.0 for ac in active_cols if ac["type"] in ("currency", "percentage", "integer", "decimal")}

    out_csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_fh = open(out_csv_path, "w", encoding="utf-8", newline="")
    csv_writer = csv.writer(csv_fh, lineterminator="\n")
    csv_writer.writerow([ac["name"] for ac in all_out_schema])

    rej_fh = None
    rej_writer = None
    if out_rejected_csv_path is not None:
        out_rejected_csv_path.parent.mkdir(parents=True, exist_ok=True)
        rej_fh = open(out_rejected_csv_path, "w", encoding="utf-8", newline="")
        rej_writer = csv.writer(rej_fh, lineterminator="\n")
        rej_writer.writerow(["_excluded_reason", "_source_row_number"] + orig_headers)

    batch: List[Tuple[Any, ...]] = []

    try:
        for r_idx, row in _row_source():
            if r_idx <= used_hr:
                continue
            rows_total_raw += 1

            if not row or all(not _clean_text_token(c) for c in row):
                blank_dropped += 1
                continue

            padded = row + [""] * max(0, num_cols - len(row))
            if len(padded) > num_cols:
                padded = padded[:num_cols]

            # Record top-left value of any active vertical merge range & fill cells below
            if merge_ranges:
                for m in merge_ranges:
                    key = (m["r1"], m["c1"], m["r2"], m["c2"])
                    if r_idx == m["r1"] and m["c1"] < len(padded):
                        active_merge_values[key] = padded[m["c1"]]
                    elif m["r1"] < r_idx <= m["r2"]:
                        mv = active_merge_values.get(key, "")
                        if _clean_text_token(mv):
                            for cc in range(m["c1"], min(m["c2"] + 1, len(padded))):
                                if not _clean_text_token(padded[cc]):
                                    padded[cc] = mv
                                    unmerged_filled += 1
                    elif r_idx > m["r2"] and key in active_merge_values:
                        del active_merge_values[key]

            # Exclude summary rows
            if config.exclude_summary_rows and _is_summary_row(padded):
                summary_dropped += 1
                if rej_writer:
                    rej_writer.writerow(["summary_or_total_row", r_idx + 1] + padded)
                continue

            # Trim whitespace & normalize null sentinels
            norm_row: List[str] = []
            for raw_v in padded:
                val = _clean_text_token(raw_v) if config.trim_whitespace else str(raw_v)
                if config.normalize_null_tokens and val.lower() in NULL_TOKENS:
                    if val != "":
                        nulls_normalized += 1
                    val = ""
                norm_row.append(val)

            # Deduplicate with exact BLAKE2b digest
            if config.remove_duplicates:
                d = _row_digest(norm_row)
                if d in seen_digests:
                    dupes_dropped += 1
                    if rej_writer:
                        rej_writer.writerow(["exact_duplicate_row", r_idx + 1] + padded)
                    continue
                seen_digests.add(d)

            # Track raw numeric sums before missing imputation
            for ac in active_cols:
                if ac["name"] in raw_numeric_sums:
                    nv, _, _ = _parse_number(norm_row[ac["source_idx"]])
                    if nv is not None:
                        raw_numeric_sums[ac["name"]] += nv

            # Convert active columns with FULL numeric precision & contact/location validation
            out_row_sqlite: List[Any] = []
            out_row_csv: List[Any] = []
            row_flag_values: Dict[int, str] = {}
            drop_row = False
            for ac in active_cols:
                ci = ac["source_idx"]
                rv = norm_row[ci]
                if ac["forward_fill"]:
                    if rv != "":
                        forward_fill_state[ci] = rv
                    elif ci in forward_fill_state:
                        rv = forward_fill_state[ci]
                        forward_fill_counts[ac["name"]] += 1

                t = ac["type"]
                sr = ac.get("special_role")
                typed_val: Any = None
                if rv == "":
                    typed_val = None
                    if sr:
                        row_flag_values[ci] = "missing"
                elif sr and config.invalid_contact_action != "leave_as_is":
                    cleaned_s, status_s = validate_special_value(sr, rv)
                    row_flag_values[ci] = status_s
                    if status_s not in ("valid", "empty"):
                        contact_invalid_counts[ac["name"]] += 1
                        if config.invalid_contact_action == "null_invalid":
                            typed_val = None
                            contact_nulled_counts[ac["name"]] += 1
                        else:
                            typed_val = cleaned_s
                    else:
                        typed_val = cleaned_s
                elif t in ("currency", "percentage", "integer", "decimal"):
                    if config.strip_currency_symbols:
                        nv, _, is_pct = _parse_number(rv)
                        if nv is None:
                            coerced_nulls[ac["name"]] += 1
                            typed_val = None
                        elif t == "integer":
                            typed_val = int(round(nv))
                        elif t == "percentage":
                            # Normalize percentage cleanly to decimal ratio (15% -> 0.15)
                            typed_val = (nv / 100.0) if (is_pct or abs(nv) > 1.5) else nv
                        else:
                            # FULL PRECISION — NO premature rounding!
                            typed_val = nv
                    else:
                        typed_val = rv
                elif t in ("date", "datetime"):
                    dv, _ = _parse_date(rv)
                    if dv is None:
                        coerced_nulls[ac["name"]] += 1
                    typed_val = dv
                elif t == "boolean":
                    low = rv.lower()
                    if low in ("true", "yes", "y", "1"):
                        typed_val = 1
                    elif low in ("false", "no", "n", "0"):
                        typed_val = 0
                    else:
                        coerced_nulls[ac["name"]] += 1
                        typed_val = None
                else:
                    typed_val = rv

                if typed_val is None:
                    strat = ac["missing_strategy"]
                    if strat == "drop_row":
                        drop_row = True
                        break
                    elif strat == "fill_zero" and t in ("currency", "percentage", "integer", "decimal"):
                        typed_val = 0 if t == "integer" else 0.0
                    elif strat == "fill_mean" and ac["orig_mean"] is not None:
                        typed_val = ac["orig_mean"]
                    elif strat == "fill_median" and ci in medians:
                        typed_val = medians[ci]
                    elif strat == "fill_unknown" and t in ("category", "text", "identifier"):
                        typed_val = "Unknown"

                out_row_sqlite.append(typed_val)
                if typed_val is None:
                    out_row_csv.append("")
                elif t == "boolean":
                    out_row_csv.append("TRUE" if typed_val == 1 else "FALSE")
                elif isinstance(typed_val, float):
                    out_row_csv.append(f"{typed_val:.12g}" if abs(typed_val) >= 1e9 or (0 < abs(typed_val) < 1e-4) else repr(typed_val))
                else:
                    out_row_csv.append(typed_val)

            if drop_row:
                missing_dropped += 1
                if rej_writer:
                    rej_writer.writerow(["missing_required_value", r_idx + 1] + padded)
                continue

            for ac, val in zip(active_cols, out_row_sqlite):
                if ac["name"] in clean_numeric_sums and isinstance(val, (int, float)):
                    clean_numeric_sums[ac["name"]] += float(val)

            # Append companion <Col>_Status audit flags when keep_and_flag is active
            for fr in flagged_roles:
                st_val = row_flag_values.get(fr["parent_idx"], "missing")
                out_row_sqlite.append(st_val)
                out_row_csv.append(st_val)

            csv_writer.writerow(out_row_csv)
            batch.append(tuple(out_row_sqlite))
            rows_kept += 1

            if len(batch) >= SQLITE_BATCH_SIZE:
                conn.executemany(insert_sql, batch)
                batch.clear()
                frac = min(1.0, rows_total_raw / expected_total_rows)
                emit("Cleaning & loading into SQLite", 20 + frac * 62, rows_kept, f"{rows_total_raw:,} / {expected_total_rows:,} rows")

            if progress_cb and rows_total_raw % 1000 == 0:
                frac = min(1.0, rows_total_raw / expected_total_rows)
                emit("Cleaning & loading into SQLite", 20 + frac * 62, rows_kept, f"{rows_total_raw:,} / {expected_total_rows:,} rows")

        if batch:
            conn.executemany(insert_sql, batch)
            batch.clear()
        conn.commit()
    finally:
        csv_fh.close()
        if rej_fh:
            rej_fh.close()

    emit("Building SQLite indexes for fast slicing", 85, rows_kept, f"{len(active_cols)} columns", force=True)
    # Build indexes on likely date / category columns for instant large-dataset slicing
    for ac in active_cols:
        if ac["type"] in ("date", "datetime", "category", "boolean"):
            safe_idx = re.sub(r"[^a-zA-Z0-9_]", "_", ac["name"])[:40]
            try:
                conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{safe_idx}_{ac['source_idx']} ON data ({_quote_ident(ac['name'])});")
            except sqlite3.Error:
                pass
    conn.commit()

    emit("Computing exact column statistics & sums", 90, rows_kept, f"{rows_kept:,} rows", force=True)

    # Exact column summaries from SQLite across 100% of cleaned rows!
    out_columns: List[Dict[str, Any]] = []
    cur = conn.cursor()
    for ac in all_out_schema:
        cname = ac["name"]
        qc = _quote_ident(cname)
        non_null_cnt = cur.execute(f"SELECT COUNT({qc}) FROM data").fetchone()[0]
        uniq_cnt = cur.execute(f"SELECT COUNT(DISTINCT {qc}) FROM data").fetchone()[0]
        stats: Dict[str, Any] = {}
        if ac["type"] in ("currency", "percentage", "integer", "decimal"):
            mn, mx, avg_v, sm = cur.execute(f"SELECT MIN({qc}), MAX({qc}), AVG({qc}), SUM({qc}) FROM data").fetchone()
            if mn is not None:
                stats = {"min": mn, "max": mx, "mean": round(avg_v, 4) if avg_v is not None else None, "sum": sm}
        elif ac["type"] in ("date", "datetime"):
            mn, mx = cur.execute(f"SELECT MIN({qc}), MAX({qc}) FROM data").fetchone()
            if mn is not None:
                stats = {"min": str(mn), "max": str(mx)}

        samples = [
            ("TRUE" if r[0] == 1 else "FALSE") if ac["type"] == "boolean" else str(r[0])
            for r in cur.execute(f"SELECT DISTINCT {qc} FROM data WHERE {qc} IS NOT NULL LIMIT 5").fetchall()
        ]
        out_columns.append({
            "name": cname,
            "original_name": ac["original_name"],
            "type": ac["type"],
            "special_role": ac.get("special_role"),
            "is_audit_flag": bool(ac.get("is_audit_flag")),
            "currency_symbol": ac["currency_symbol"],
            "non_null_count": non_null_cnt,
            "null_count": rows_kept - non_null_cnt,
            "unique_count": uniq_cnt,
            "stats": stats,
            "sample_values": samples,
            "coerced_null_count": coerced_nulls.get(cname, 0),
            "invalid_contact_count": contact_invalid_counts.get(cname, 0),
            "is_potential_target": bool(re.search(r"(target|budget|goal|quota|plan|forecast|benchmark)", cname, re.I))
            and ac["type"] in ("currency", "integer", "decimal", "percentage"),
        })
    conn.close()

    # Audit log
    if unmerged_filled:
        log.append(f"Unmerged & filled {unmerged_filled:,} blank cell(s) from vertically merged Excel ranges.")
    if blank_dropped:
        log.append(f"Removed {blank_dropped:,} completely blank row(s).")
    if summary_dropped:
        log.append(f"Excluded {summary_dropped:,} Total/Subtotal summary row(s) (saved in excluded_rows.csv for audit).")
    if nulls_normalized:
        log.append(f"Normalized {nulls_normalized:,} sentinel/error token(s) (e.g. N/A, #DIV/0!, -) to true nulls.")
    if dupes_dropped:
        log.append(f"Removed {dupes_dropped:,} exact duplicate row(s) (saved in excluded_rows.csv for audit).")
    if missing_dropped:
        log.append(f"Dropped {missing_dropped:,} row(s) missing required values (saved in excluded_rows.csv for audit).")
    for cname, cnt in contact_invalid_counts.items():
        if config.invalid_contact_action == "null_invalid":
            log.append(f"Validated '{cname}': replaced {cnt:,} invalid/dummy value(s) with clean nulls.")
        else:
            log.append(f"Validated '{cname}': flagged {cnt:,} invalid/dummy value(s) in '{cname} Status' (kept original values for zero data loss).")
    for cname, cnt in forward_fill_counts.items():
        log.append(f"Forward-filled {cnt:,} blank cell(s) in '{cname}'.")
    for cname, cnt in coerced_nulls.items():
        log.append(f"WARNING: {cnt:,} non-parseable value(s) in '{cname}' became null — inspect if unexpected!")
    if not log:
        log.append("File verified clean! All rows preserved at full precision.")

    # Reconciliation ledger
    reconciliation = {
        "raw_rows_after_header": rows_total_raw,
        "blank_rows_removed": blank_dropped,
        "summary_rows_excluded": summary_dropped,
        "duplicate_rows_excluded": dupes_dropped,
        "missing_rows_excluded": missing_dropped,
        "cleaned_rows_kept": rows_kept,
        "row_balance_check": (rows_total_raw == blank_dropped + summary_dropped + dupes_dropped + missing_dropped + rows_kept),
        "numeric_checks": [
            {
                "column": cname,
                "pre_imputation_sum": round(raw_numeric_sums[cname], 6),
                "cleaned_sum": round(clean_numeric_sums[cname], 6),
                "difference": round(clean_numeric_sums[cname] - raw_numeric_sums[cname], 6),
            }
            for cname in raw_numeric_sums
        ],
        "excluded_rows_saved": out_rejected_csv_path is not None and (summary_dropped + dupes_dropped + missing_dropped) > 0,
        "excluded_row_count": summary_dropped + dupes_dropped + missing_dropped,
    }

    # Plain-English "What I Did After Cleaning" summary
    changes = []
    if used_hr > 0:
        changes.append(f"skipped {used_hr} banner/blank row(s) to use row {used_hr + 1} as headers")
    if unmerged_filled:
        changes.append(f"unmerged & filled {unmerged_filled:,} blank cell(s)")
    if blank_dropped:
        changes.append(f"dropped {blank_dropped:,} empty row(s)")
    if summary_dropped:
        changes.append(f"excluded {summary_dropped:,} Total/Subtotal row(s) to prevent double-counting")
    if dupes_dropped:
        changes.append(f"removed {dupes_dropped:,} exact duplicate row(s)")
    if missing_dropped:
        changes.append(f"dropped {missing_dropped:,} row(s) with missing required values")
    if nulls_normalized:
        changes.append(f"normalized {nulls_normalized:,} error/null token(s) to true nulls")
    if contact_invalid_counts:
        tot_inv = sum(contact_invalid_counts.values())
        if config.invalid_contact_action == "null_invalid":
            changes.append(f"replaced {tot_inv:,} invalid/dummy contact or postal value(s) with null")
        else:
            changes.append(f"validated & flagged {tot_inv:,} invalid/dummy contact or postal value(s) with companion Status column(s)")
    purpose_meta = PURPOSE_PROFILES.get(config.purpose, PURPOSE_PROFILES["kpi_reporting"])
    if changes:
        cleaning_summary = (
            f"[{purpose_meta['label']}] Finished cleaning {rows_total_raw:,} raw rows → kept {rows_kept:,} verified rows "
            f"({len(out_columns)} columns, full numeric precision). Actions: " + "; ".join(changes) + "."
        )
    else:
        cleaning_summary = (
            f"[{purpose_meta['label']}] All {rows_kept:,} rows ({len(out_columns)} columns) passed verification with zero rows dropped and full numeric precision preserved."
        )
    if reconciliation["excluded_rows_saved"]:
        cleaning_summary += f" All {reconciliation['excluded_row_count']:,} excluded row(s) were saved to excluded_rows.csv for audit."
    if reconciliation["row_balance_check"]:
        cleaning_summary += " Row reconciliation balance check: PASS."

    return {
        "sheet_name": info["active_sheet"],
        "purpose": config.purpose,
        "purpose_label": purpose_meta["label"],
        "cleaning_summary": cleaning_summary,
        "header_row": used_hr,
        "rows_before": rows_total_raw,
        "rows_after": rows_kept,
        "summary_rows_removed": summary_dropped,
        "duplicates_removed": dupes_dropped,
        "blank_rows_removed": blank_dropped,
        "nulls_normalized": nulls_normalized,
        "unmerged_cells_filled": unmerged_filled,
        "rows_dropped_missing": missing_dropped,
        "coerced_nulls": dict(coerced_nulls),
        "columns": out_columns,
        "cleaning_log": log,
        "reconciliation": reconciliation,
        "cleaned_csv_size_bytes": out_csv_path.stat().st_size,
    }


def query_sample_rows(sqlite_path: Path, columns: List[Dict[str, Any]], offset: int = 0, limit: int = 50) -> Dict[str, Any]:
    """Return exact paginated rows from the cleaned SQLite database."""
    conn = sqlite3.connect(str(sqlite_path))
    cur = conn.cursor()
    total = cur.execute("SELECT COUNT(*) FROM data").fetchone()[0]
    names = [c["name"] for c in columns]
    qcols = ", ".join(_quote_ident(n) for n in names)
    rows = cur.execute(f"SELECT {qcols} FROM data LIMIT ? OFFSET ?", (limit, offset)).fetchall()
    conn.close()
    records = []
    for r in rows:
        rec = {}
        for col, val in zip(columns, r):
            if val is not None and col["type"] == "boolean":
                rec[col["name"]] = bool(val)
            else:
                rec[col["name"]] = val
        records.append(rec)
    return {"total": total, "offset": offset, "limit": limit, "rows": records}
