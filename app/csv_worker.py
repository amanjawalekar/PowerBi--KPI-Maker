"""Top-level Windows-safe worker module for multi-core CSV chunk scanning.

Used by ProcessPoolExecutor on heavy CSV files so all chunks scan in true parallel
across multiple CPU cores, then merge mathematically without losing a single row.
"""

from __future__ import annotations

import csv
import hashlib
import io
from pathlib import Path
from typing import Any, Dict, List, Tuple


def _digest_row(row: List[str]) -> bytes:
    h = hashlib.blake2b(digest_size=16)
    for cell in row:
        b = cell.strip().lower().encode("utf-8", errors="replace")
        h.update(len(b).to_bytes(4, "little", signed=False))
        h.update(b)
    return h.digest()


def scan_csv_byte_chunk(args: Tuple[str, str, str, int, int, int, List[str]]) -> Dict[str, Any]:
    """Scan an exact newline-aligned byte slice [start, end) of a CSV file on one CPU core."""
    file_path_str, encoding, delimiter, start_byte, end_byte, num_cols, col_names = args
    from app.file_handler import _ColumnAccumulator, _clean_text_token, _is_summary_row

    accs = [_ColumnAccumulator(i, col_names[i] if i < len(col_names) else f"c{i}") for i in range(num_cols)]
    summary_count = 0
    summary_samples: List[List[str]] = []
    blank_count = 0
    ragged_count = 0
    data_count = 0
    local_dupes = 0
    seen_digests: List[bytes] = []
    digest_set = set()
    sample_rows: List[Tuple[bool, List[str]]] = []

    with open(file_path_str, "rb") as bf:
        bf.seek(start_byte)
        raw_bytes = bf.read(max(0, end_byte - start_byte))

    text = raw_bytes.decode(encoding, errors="replace")
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    for row in reader:
        if row and len(row) == 1 and row[0].strip().startswith("#"):
            continue
        if not row or all(not _clean_text_token(c) for c in row):
            blank_count += 1
            continue
        if len(row) != num_cols:
            ragged_count += 1
        padded = row + [""] * max(0, num_cols - len(row))
        if len(padded) > num_cols:
            padded = padded[:num_cols]
        is_sum = _is_summary_row(padded)
        if is_sum:
            summary_count += 1
            if len(summary_samples) < 5:
                summary_samples.append([_clean_text_token(x) for x in padded[:5]])
        else:
            data_count += 1
            d = _digest_row(padded)
            if d in digest_set:
                local_dupes += 1
            else:
                digest_set.add(d)
                seen_digests.append(d)
            for ci in range(num_cols):
                accs[ci].update(padded[ci])
        if len(sample_rows) < 25:
            sample_rows.append((is_sum, [_clean_text_token(x) for x in padded]))

    # Serialize accumulator states (lightweight dicts) for fast IPC merge
    acc_states = []
    for a in accs:
        acc_states.append({
            "total": a.total,
            "null_count": a.null_count,
            "non_null": a.non_null,
            "whitespace_hits": a.whitespace_hits,
            "error_hits": a.error_hits,
            "bool_hits": a.bool_hits,
            "leading_zeros": a.leading_zeros,
            "mixed_currency_str": a.mixed_currency_str,
            "acct_parens": a.acct_parens,
            "eu_decimal": a.eu_decimal,
            "pct_hits": a.pct_hits,
            "pct_decimal_hits": a.pct_decimal_hits,
            "date_hits": a.date_hits,
            "datetime_hits": a.datetime_hits,
            "date_min": a.date_min,
            "date_max": a.date_max,
            "num_hits": a.num_hits,
            "num_all_int": a.num_all_int,
            "num_min": a.num_min,
            "num_max": a.num_max,
            "num_sum": a.num_sum,
            "num_mean": a.num_mean,
            "num_m2": a.num_m2,
            "curr_syms": dict(a.curr_syms),
            "samples": a.samples,
            "uniques": list(a.uniques) if not a.unique_overflow else [],
            "unique_overflow": a.unique_overflow,
            "unique_approx_count": a.unique_approx_count,
            "invalid_counts": dict(a.invalid_counts),
            "invalid_samples": a.invalid_samples,
        })

    return {
        "bytes_processed": end_byte - start_byte,
        "summary_count": summary_count,
        "summary_samples": summary_samples,
        "blank_count": blank_count,
        "ragged_count": ragged_count,
        "data_count": data_count,
        "local_dupes": local_dupes,
        "digests": seen_digests,
        "sample_rows": sample_rows,
        "acc_states": acc_states,
    }
