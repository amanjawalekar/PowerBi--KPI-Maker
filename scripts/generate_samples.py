"""Generate realistic messy sample CSV and Excel (.xlsx) datasets for testing."""

from __future__ import annotations

import codecs
import csv
import datetime as dt
import random
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "sample_data"
SAMPLES.mkdir(parents=True, exist_ok=True)


def generate_messy_csv() -> Path:
    rng = random.Random(42)
    out = SAMPLES / "ecommerce_orders.csv"
    regions = ["North America", "Europe", "Asia-Pacific", "Latin America"]
    categories = ["Electronics", "Apparel", "Home & Kitchen", "Beauty"]
    channels = ["Organic", "Paid Search", "Email", "Social"]
    start = dt.date(2025, 1, 1)

    rows = []
    # Title banner rows that break naive importers!
    rows.append(["Quarterly E-Commerce Orders Export (CONFIDENTIAL)", "", "", "", "", "", "", "", "", ""])
    rows.append(["Generated: 2026-01-15  |  Source: Storefront ERP", "", "", "", "", "", "", "", "", ""])
    rows.append(["", "", "", "", "", "", "", "", "", ""])
    rows.append([
        "Order ID", "Order Date", "Region ", "Category", "Channel",
        "Revenue", "Revenue Target", "Cost", "Units Sold", "Return Rate"
    ])

    total_rev = 0.0
    total_tgt = 0.0
    total_cost = 0.0
    total_units = 0

    for i in range(1, 321):
        d = start + dt.timedelta(days=rng.randint(0, 364))
        reg = rng.choice(regions)
        cat = rng.choice(categories)
        chan = rng.choice(channels)
        units = rng.randint(1, 12)
        unit_price = rng.uniform(22, 190)
        rev = round(units * unit_price, 2)
        tgt = round(rev * rng.uniform(0.88, 1.18), 2)
        cost = round(rev * rng.uniform(0.45, 0.72), 2)
        ret_rate = round(rng.uniform(0.5, 9.5), 1)

        total_rev += rev
        total_tgt += tgt
        total_cost += cost
        total_units += units

        # Inject real-world messiness
        date_str = d.strftime("%Y-%m-%d") if i % 3 else (d.strftime("%m/%d/%Y") if i % 2 else d.strftime("%d-%b-%Y"))
        rev_str = f"${rev:,.2f}" if i % 4 else f"  ${rev:,.2f} "
        cost_str = f"${cost:,.2f}" if i % 15 else f"({cost:,.2f})"  # accounting parens
        ret_str = f"{ret_rate}%" if i % 19 else "N/A"
        reg_str = f" {reg}  " if i % 11 == 0 else reg

        rec = [f"ORD-{10000 + i}", date_str, reg_str, cat, chan, rev_str, f"${tgt:,.2f}", cost_str, str(units), ret_str]
        rows.append(rec)
        # Inject exact duplicates
        if i in (25, 110, 240):
            rows.append(rec)

    # Inject a blank row + Grand Total summary row (must NOT be double-counted!)
    rows.append(["", "", "", "", "", "", "", "", "", ""])
    rows.append(["Grand Total", "", "", "", "", f"${total_rev:,.2f}", f"${total_tgt:,.2f}", f"${total_cost:,.2f}", str(total_units), ""])

    with open(out, "wb") as f:
        f.write(codecs.BOM_UTF8)
        text_buf = []
        import io
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerows(rows)
        f.write(buf.getvalue().encode("utf-8"))
    return out


def _col_letter(idx: int) -> str:
    s = ""
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


def _date_to_serial(d: dt.date) -> int:
    return (d - dt.date(1899, 12, 30)).days


def generate_messy_xlsx() -> Path:
    rng = random.Random(7)
    out = SAMPLES / "messy_sales_report.xlsx"

    regions = ["West", "East", "Central", "South"]
    products = ["Enterprise Suite", "Pro Plan", "Analytics Add-on", "Support SLA"]
    start = dt.date(2025, 1, 1)

    # Build worksheet XML rows directly (zero openpyxl dependency!)
    # Style 0: general, Style 1: date (numFmtId=14), Style 2: currency (numFmtId=164), Style 3: percent (numFmtId=10)
    def str_cell(ref: str, val: str, style: int = 0) -> str:
        return f'<c r="{ref}" t="inlineStr" s="{style}"><is><t>{escape(val)}</t></is></c>'

    def num_cell(ref: str, val: float | int, style: int = 0, formula: str | None = None) -> str:
        f_tag = f"<f>{escape(formula)}</f>" if formula else ""
        return f'<c r="{ref}" s="{style}">{f_tag}<v>{val}</v></c>'

    def err_cell(ref: str, err: str) -> str:
        return f'<c r="{ref}" t="e"><v>{escape(err)}</v></c>'

    ws_rows = []
    # Row 1: merged banner title
    ws_rows.append(f'<row r="1">{str_cell("A1", "FY2025 Regional Sales KPI Report — Finance Copy")}</row>')
    # Row 2: blank
    ws_rows.append('<row r="2"/>')
    # Row 3: real headers
    headers = ["Deal ID", "Close Date", "Region", "Product Line", "Revenue", "Target", "Profit", "Conversion Rate"]
    ws_rows.append('<row r="3">' + "".join(str_cell(f"{_col_letter(i)}3", h) for i, h in enumerate(headers)) + '</row>')

    r_num = 4
    total_rev = 0.0
    total_tgt = 0.0
    total_profit = 0.0
    merged_cells = ['<mergeCell ref="A1:H1"/>']

    for idx in range(1, 201):
        d = start + dt.timedelta(days=rng.randint(0, 364))
        reg = regions[(idx - 1) // 50]
        prod = rng.choice(products)
        rev = round(rng.uniform(4500, 48000), 2)
        tgt = round(rev * rng.uniform(0.85, 1.15), 2)
        profit = round(rev * rng.uniform(0.18, 0.42), 2)
        conv = round(rng.uniform(0.08, 0.48), 4)
        total_rev += rev
        total_tgt += tgt
        total_profit += profit

        cells = [
            str_cell(f"A{r_num}", f"DL-{2000 + idx}"),
            num_cell(f"B{r_num}", _date_to_serial(d), style=1),
        ]
        # Vertically merge Region for rows 4..6 as a real-world test
        if r_num == 4:
            cells.append(str_cell(f"C{r_num}", reg))
            merged_cells.append('<mergeCell ref="C4:C6"/>')
        elif r_num in (5, 6):
            cells.append(str_cell(f"C{r_num}", ""))
        else:
            cells.append(str_cell(f"C{r_num}", reg))

        cells.append(str_cell(f"D{r_num}", prod))
        cells.append(num_cell(f"E{r_num}", rev, style=2))
        cells.append(num_cell(f"F{r_num}", tgt, style=2))
        # Formula cell with cached value
        cells.append(num_cell(f"G{r_num}", profit, style=2, formula=f"E{r_num}*{round(profit/rev, 4)}"))
        if idx in (17, 94):
            cells.append(err_cell(f"H{r_num}", "#DIV/0!"))
        else:
            cells.append(num_cell(f"H{r_num}", conv, style=3))

        row_xml = f'<row r="{r_num}">' + "".join(cells) + "</row>"
        ws_rows.append(row_xml)
        r_num += 1

        # Add 2 duplicate rows
        if idx in (30, 120):
            dup_cells = [
                str_cell(f"A{r_num}", f"DL-{2000 + idx}"),
                num_cell(f"B{r_num}", _date_to_serial(d), style=1),
                str_cell(f"C{r_num}", reg),
                str_cell(f"D{r_num}", prod),
                num_cell(f"E{r_num}", rev, style=2),
                num_cell(f"F{r_num}", tgt, style=2),
                num_cell(f"G{r_num}", profit, style=2, formula=f"E{r_num}*{round(profit/rev, 4)}"),
                num_cell(f"H{r_num}", conv, style=3),
            ]
            ws_rows.append(f'<row r="{r_num}">' + "".join(dup_cells) + "</row>")
            r_num += 1

    # Summary row
    ws_rows.append(
        f'<row r="{r_num}">'
        + str_cell(f"A{r_num}", "Total")
        + num_cell(f"E{r_num}", round(total_rev, 2), style=2)
        + num_cell(f"F{r_num}", round(total_tgt, 2), style=2)
        + num_cell(f"G{r_num}", round(total_profit, 2), style=2)
        + "</row>"
    )

    sheet1_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(ws_rows)}</sheetData>'
        f'<mergeCells count="{len(merged_cells)}">{"".join(merged_cells)}</mergeCells>'
        '</worksheet>'
    )
    sheet2_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData>'
        f'<row r="1">{str_cell("A1", "Note")}{str_cell("B1", "Value")}</row>'
        f'<row r="2">{str_cell("A2", "Currency")}{str_cell("B2", "USD")}</row>'
        f'<row r="3">{str_cell("A3", "Owner")}{str_cell("B3", "FP&A Team")}</row>'
        '</sheetData>'
        '</worksheet>'
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<workbookPr date1904="false"/>'
        '<sheets>'
        '<sheet name="Sales_KPI_Data" sheetId="1" r:id="rId1"/>'
        '<sheet name="Notes" sheetId="2" r:id="rId2"/>'
        '</sheets>'
        '</workbook>'
    )
    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '</Relationships>'
    )
    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<numFmts count="1"><numFmt numFmtId="164" formatCode="$#,##0.00"/></numFmts>'
        '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
        '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>'
        '<borders count="1"><border/></borders>'
        '<cellXfs count="4">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>'
        '<xf numFmtId="14" fontId="0" fillId="0" borderId="0"/>'
        '<xf numFmtId="164" fontId="0" fillId="0" borderId="0"/>'
        '<xf numFmtId="10" fontId="0" fillId="0" borderId="0"/>'
        '</cellXfs>'
        '</styleSheet>'
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '</Types>'
    )

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)
        zf.writestr("xl/worksheets/sheet2.xml", sheet2_xml)
    return out


if __name__ == "__main__":
    p1 = generate_messy_csv()
    p2 = generate_messy_xlsx()
    print(f"Generated: {p1} ({p1.stat().st_size} bytes)")
    print(f"Generated: {p2} ({p2.stat().st_size} bytes)")
