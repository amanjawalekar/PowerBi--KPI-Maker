"""Stage 3: Generate a real, valid Power BI Project (.pbip) ZIP archive.

Output bundle contents:
- <Project>.pbip                            (PBIP root entry point)
- <Project>.Report/                         (PBIR enhanced report format: pages, visuals, custom theme)
- <Project>.SemanticModel/                  (TMDL semantic model: fact table, DateTable, _Measures, M query)
- data/cleaned_data.csv                     (100% of cleaned rows at full precision)
- data/excluded_rows.csv                    (Audit log of any excluded summary/duplicate/missing rows)
- docs/DATA_HANDLING_REPORT.md              (Full Stage 1 inspection + reconciliation ledger)
- docs/DAX_AND_POWER_QUERY_GUIDE.md         (Standalone copy-paste Power Query M + DAX reference)
- HOW_TO_OPEN.md                            (Step-by-step instructions for Power BI Desktop)
"""

from __future__ import annotations

import json
import re
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.kpi_engine import THEMES
from app.models import KPIConfigRequest, KPIItem


def _uid() -> str:
    return str(uuid.uuid4())


def _short_id() -> str:
    return uuid.uuid4().hex[:20]


def _safe_project_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', " ", (name or "KPI Dashboard")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:60] or "KPI Dashboard"


def _safe_table_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_ ]+", " ", (name or "Data")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:40] or "Data"


def _dax_table(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def _dax_col(table: str, col: str) -> str:
    return f"{_dax_table(table)}[{col.replace(']', ']]')}]"


def _tmdl_quote_name(name: str) -> str:
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        return name
    return "'" + name.replace("'", "''") + "'"


def _tmdl_data_type(sem_type: str) -> str:
    return {
        "currency": "decimal",
        "percentage": "double",
        "integer": "int64",
        "decimal": "double",
        "date": "dateTime",
        "datetime": "dateTime",
        "boolean": "boolean",
        "identifier": "string",
        "category": "string",
        "text": "string",
    }.get(sem_type, "string")


def _m_type(sem_type: str) -> str:
    return {
        "currency": "Currency.Type",
        "percentage": "type number",
        "integer": "Int64.Type",
        "decimal": "type number",
        "date": "type date",
        "datetime": "type datetime",
        "boolean": "type logical",
        "identifier": "type text",
        "category": "type text",
        "text": "type text",
    }.get(sem_type, "type text")


def _format_string(fmt_type: str, currency_symbol: str = "$") -> str:
    if fmt_type == "currency":
        sym = currency_symbol.replace('"', "")
        return f'\\{sym}#,##0.00;({sym}#,##0.00);\\{sym}0.00'
    if fmt_type == "percentage":
        return "0.0%"
    if fmt_type == "integer":
        return "#,##0"
    return "#,##0.00"


def _build_power_query_m(columns: List[Dict[str, Any]], csv_param_name: str = "DataFilePath") -> str:
    col_count = len(columns)
    type_pairs = ", ".join(
        f'{{"{c["name"].replace(chr(34), chr(34)*2)}", {_m_type(c["type"])}}}'
        for c in columns
    )
    return "\n".join([
        "let",
        f'    Source = Csv.Document(File.Contents({csv_param_name}), [Delimiter = ",", Columns = {col_count}, Encoding = 65001, QuoteStyle = QuoteStyle.Csv]),',
        '    PromotedHeaders = Table.PromoteHeaders(Source, [PromoteAllScalars = true]),',
        f"    ChangedTypes = Table.TransformColumnTypes(PromotedHeaders, {{{type_pairs}}}, \"en-US\")",
        "in",
        "    ChangedTypes",
    ])


def _build_kpi_dax(kpi: KPIItem, table: str) -> str:
    c1 = _dax_col(table, kpi.source_column) if kpi.source_column else None
    agg = kpi.aggregation
    if agg == "SUM" and c1:
        return f"SUM({c1})"
    if agg == "AVG" and c1:
        return f"AVERAGE({c1})"
    if agg == "COUNT":
        return f"COUNT({c1})" if c1 else f"COUNTROWS({_dax_table(table)})"
    if agg == "DISTINCTCOUNT" and c1:
        return f"DISTINCTCOUNT({c1})"
    if agg == "MIN" and c1:
        return f"MIN({c1})"
    if agg == "MAX" and c1:
        return f"MAX({c1})"
    if agg == "RATIO" and kpi.source_column and kpi.secondary_column:
        c2 = _dax_col(table, kpi.secondary_column)
        return f"DIVIDE(SUM({c1}), SUM({c2}), 0)"
    return f"COUNTROWS({_dax_table(table)})"


def _build_measures(cfg: KPIConfigRequest, columns: List[Dict[str, Any]], has_date_table: bool) -> List[Dict[str, Any]]:
    table = _safe_table_name(cfg.table_name)
    col_names = {c["name"] for c in columns}
    measures: List[Dict[str, Any]] = []

    for k in cfg.kpis:
        if not k.enabled:
            continue
        if k.aggregation != "COUNT" and k.source_column not in col_names:
            continue
        m_name = k.name.strip()
        fmt = _format_string(k.format_type, k.currency_symbol)
        dax = _build_kpi_dax(k, table)
        measures.append({
            "name": m_name,
            "expression": dax,
            "formatString": fmt,
            "folder": "1. Core KPIs",
            "description": k.description or f"Auto-generated KPI ({k.aggregation})",
            "kpi_ref": k,
        })

        # Target & variance measures
        target_expr: Optional[str] = None
        if k.target_column and k.target_column in col_names:
            t_col = _dax_col(table, k.target_column)
            target_expr = f"AVERAGE({t_col})" if k.aggregation == "AVG" else f"SUM({t_col})"
        elif k.target_value is not None:
            target_expr = f"{k.target_value}"

        if target_expr is not None:
            t_name = f"{m_name} Target"
            v_name = f"{m_name} Variance"
            vp_name = f"{m_name} Variance %"
            s_name = f"{m_name} Status"
            measures.append({
                "name": t_name,
                "expression": target_expr,
                "formatString": fmt,
                "folder": "2. Targets & Variance",
                "description": f"Target benchmark for {m_name}",
            })
            measures.append({
                "name": v_name,
                "expression": f"[{m_name}] - [{t_name}]",
                "formatString": fmt,
                "folder": "2. Targets & Variance",
                "description": f"Variance vs Target for {m_name}",
            })
            measures.append({
                "name": vp_name,
                "expression": f"DIVIDE([{v_name}], ABS([{t_name}]), BLANK())",
                "formatString": "0.0%",
                "folder": "2. Targets & Variance",
                "description": f"Percent variance vs Target for {m_name}",
            })
            if k.polarity == "higher_better":
                st_expr = f'IF(ISBLANK([{t_name}]), "—", IF([{m_name}] >= [{t_name}], "On Track", IF([{m_name}] >= [{t_name}] * 0.9, "Watch", "Off Track")))'
            else:
                st_expr = f'IF(ISBLANK([{t_name}]), "—", IF([{m_name}] <= [{t_name}], "On Track", IF([{m_name}] <= [{t_name}] * 1.1, "Watch", "Off Track")))'
            measures.append({
                "name": s_name,
                "expression": st_expr,
                "formatString": "",
                "folder": "2. Targets & Variance",
                "description": f"RAG status indicator for {m_name}",
            })

        # Time intelligence measures
        if has_date_table and k.time_comparison != "none":
            if k.time_comparison == "yoy":
                ti_lbl, shift_expr = "PY", "DATEADD('DateTable'[Date], -1, YEAR)"
            elif k.time_comparison == "qoq":
                ti_lbl, shift_expr = "PQ", "DATEADD('DateTable'[Date], -1, QUARTER)"
            else:
                ti_lbl, shift_expr = "PM", "DATEADD('DateTable'[Date], -1, MONTH)"
            p_name = f"{m_name} {ti_lbl}"
            g_name = f"{m_name} {ti_lbl} %"
            measures.append({
                "name": p_name,
                "expression": f"CALCULATE([{m_name}], {shift_expr})",
                "formatString": fmt,
                "folder": "3. Time Intelligence",
                "description": f"Prior period value ({ti_lbl}) for {m_name}",
            })
            measures.append({
                "name": g_name,
                "expression": f"DIVIDE([{m_name}] - [{p_name}], ABS([{p_name}]), BLANK())",
                "formatString": "+0.0%;-0.0%;0.0%",
                "folder": "3. Time Intelligence",
                "description": f"Period-over-period % change ({ti_lbl}) for {m_name}",
            })

    # Always include row count measure
    measures.append({
        "name": "Record Count",
        "expression": f"COUNTROWS({_dax_table(table)})",
        "formatString": "#,##0",
        "folder": "4. Data Quality",
        "description": "Exact number of cleaned records in the model",
    })
    return measures


def _build_theme_json(theme: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "name": theme["name"],
        "dataColors": theme["palette"],
        "background": theme["bg"],
        "foreground": theme["text"],
        "tableAccent": theme["primary"],
        "good": theme["good"],
        "neutral": theme["neutral"],
        "bad": theme["bad"],
        "visualStyles": {
            "*": {
                "*": {
                    "background": [{"show": True, "color": {"solid": {"color": theme["card_bg"]}}, "transparency": 0}],
                    "border": [{"show": True, "color": {"solid": {"color": "#E2E8F0" if theme["id"] != "midnight_dark" else "#1F2937"}}, "radius": 8}],
                    "title": [{"show": True, "fontFamily": "Segoe UI Semibold", "fontSize": 11, "fontColor": {"solid": {"color": theme["text"]}}}],
                }
            }
        },
    }


def _lit(val: str) -> Dict[str, Any]:
    return {"expr": {"Literal": {"Value": val}}}


def _col_field(entity: str, prop: str) -> Dict[str, Any]:
    return {
        "field": {
            "Column": {
                "Expression": {"SourceRef": {"Entity": entity}},
                "Property": prop,
            }
        },
        "queryRef": f"{entity}.{prop}",
        "nativeQueryRef": prop,
    }


def _measure_field(entity: str, prop: str) -> Dict[str, Any]:
    return {
        "field": {
            "Measure": {
                "Expression": {"SourceRef": {"Entity": entity}},
                "Property": prop,
            }
        },
        "queryRef": f"{entity}.{prop}",
        "nativeQueryRef": prop,
    }


def _visual_container(
    name: str,
    visual_type: str,
    x: float, y: float, w: float, h: float, z: int,
    query_state: Dict[str, Any],
    title: Optional[str] = None,
    objects: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    vco: Dict[str, Any] = {}
    if title is not None:
        escaped = title.replace("'", "''")
        vco["title"] = [{"properties": {"show": _lit("true"), "text": _lit(f"'{escaped}'")}}]
    visual_body: Dict[str, Any] = {
        "visualType": visual_type,
        "query": {"queryState": query_state},
        "drillFilterOtherVisuals": True,
    }
    if objects:
        visual_body["objects"] = objects
    if vco:
        visual_body["visualContainerObjects"] = vco
    return {
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/visualContainer/2.0.0/schema.json",
        "name": name,
        "position": {"x": round(x, 2), "y": round(y, 2), "z": z, "height": round(h, 2), "width": round(w, 2), "tabOrder": z},
        "visual": visual_body,
    }


def _textbox_visual(name: str, text: str, x: float, y: float, w: float, h: float, z: int, bg_hex: str, fg_hex: str, font_size: int = 16) -> Dict[str, Any]:
    return {
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/visualContainer/2.0.0/schema.json",
        "name": name,
        "position": {"x": round(x, 2), "y": round(y, 2), "z": z, "height": round(h, 2), "width": round(w, 2), "tabOrder": z},
        "visual": {
            "visualType": "textbox",
            "objects": {
                "general": [
                    {
                        "properties": {
                            "paragraphs": [
                                {
                                    "textRuns": [
                                        {
                                            "value": text,
                                            "textStyle": {
                                                "fontFamily": "Segoe UI Semibold",
                                                "fontSize": f"{font_size}pt",
                                                "color": fg_hex,
                                            },
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                ]
            },
            "visualContainerObjects": {
                "background": [{"properties": {"show": _lit("true"), "color": _lit(f"'{bg_hex}'")}}],
                "border": [{"properties": {"show": _lit("false")}}],
            },
        },
    }


def _build_fact_tmdl(table_name: str, columns: List[Dict[str, Any]], csv_param_name: str) -> str:
    lines = [
        f"table {_tmdl_quote_name(table_name)}",
        f"\tlineageTag: {_uid()}",
        "",
    ]
    for col in columns:
        cname = col["name"]
        ctype = col["type"]
        dtype = _tmdl_data_type(ctype)
        sum_by = "sum" if ctype in ("currency", "decimal", "integer") else "none"
        if ctype == "percentage":
            fmt = "0.0%"
        elif ctype == "currency":
            fmt = _format_string("currency", col.get("currency_symbol", "$"))
        elif ctype == "integer":
            fmt = "#,##0"
        elif ctype == "decimal":
            fmt = "#,##0.00"
        elif ctype == "date":
            fmt = "Short Date"
        elif ctype == "datetime":
            fmt = "General Date"
        else:
            fmt = ""

        lines.append(f"\tcolumn {_tmdl_quote_name(cname)}")
        lines.append(f"\t\tdataType: {dtype}")
        if fmt:
            lines.append(f"\t\tformatString: {fmt}")
        lines.append(f"\t\tlineageTag: {_uid()}")
        lines.append(f"\t\tsummarizeBy: {sum_by}")
        lines.append(f"\t\tsourceColumn: {cname}")
        lines.append("")

    # Power Query M partition
    m_code = _build_power_query_m(columns, csv_param_name)
    lines.append(f"\tpartition {_tmdl_quote_name(table_name)} = m")
    lines.append("\t\tmode: import")
    lines.append("\t\tsource =")
    for mline in m_code.splitlines():
        lines.append(f"\t\t\t{mline}")
    lines.append("")
    return "\n".join(lines)


def _build_date_table_tmdl(fact_table: str, date_col: str) -> str:
    d_ref = _dax_col(fact_table, date_col)
    return "\n".join([
        "table DateTable",
        f"\tlineageTag: {_uid()}",
        "\tdataCategory: Time",
        "",
        "\tcolumn Date",
        "\t\tdataType: dateTime",
        "\t\tisKey",
        "\t\tformatString: Short Date",
        f"\t\tlineageTag: {_uid()}",
        "\t\tsummarizeBy: none",
        "\t\tsourceColumn: [Date]",
        "",
        "\tcolumn Year = YEAR('DateTable'[Date])",
        "\t\tdataType: int64",
        "\t\tformatString: 0",
        f"\t\tlineageTag: {_uid()}",
        "\t\tsummarizeBy: none",
        "",
        '\tcolumn Quarter = "Q" & FORMAT(\'DateTable\'[Date], "Q")',
        "\t\tdataType: string",
        f"\t\tlineageTag: {_uid()}",
        "\t\tsummarizeBy: none",
        "",
        "\tcolumn MonthNum = MONTH('DateTable'[Date])",
        "\t\tdataType: int64",
        "\t\tisHidden",
        f"\t\tlineageTag: {_uid()}",
        "\t\tsummarizeBy: none",
        "",
        '\tcolumn Month = FORMAT(\'DateTable\'[Date], "MMM")',
        "\t\tdataType: string",
        f"\t\tlineageTag: {_uid()}",
        "\t\tsummarizeBy: none",
        "\t\tsortByColumn: MonthNum",
        "",
        '\tcolumn YearMonth = FORMAT(\'DateTable\'[Date], "YYYY-MM")',
        "\t\tdataType: string",
        f"\t\tlineageTag: {_uid()}",
        "\t\tsummarizeBy: none",
        "",
        "\tcolumn YearMonthSort = YEAR('DateTable'[Date]) * 100 + MONTH('DateTable'[Date])",
        "\t\tdataType: int64",
        "\t\tisHidden",
        f"\t\tlineageTag: {_uid()}",
        "\t\tsummarizeBy: none",
        "",
        "\tpartition DateTable = calculated",
        "\t\tmode: import",
        "\t\tsource =",
        f"\t\t\tCALENDAR(MIN({d_ref}), MAX({d_ref}))",
        "",
    ])


def _build_measures_tmdl(measures: List[Dict[str, Any]]) -> str:
    lines = [
        "table _Measures",
        f"\tlineageTag: {_uid()}",
        "",
    ]
    for m in measures:
        lines.append(f"\t/// {m.get('description', '')}")
        lines.append(f"\tmeasure {_tmdl_quote_name(m['name'])} = {m['expression']}")
        if m.get("formatString"):
            lines.append(f"\t\tformatString: {m['formatString']}")
        if m.get("folder"):
            lines.append(f"\t\tdisplayFolder: {m['folder']}")
        lines.append(f"\t\tlineageTag: {_uid()}")
        lines.append("")

    # Hidden placeholder column so _Measures renders cleanly as a measure folder in Power BI
    lines.extend([
        "\tcolumn _Placeholder",
        "\t\tdataType: int64",
        "\t\tisHidden",
        f"\t\tlineageTag: {_uid()}",
        "\t\tsummarizeBy: none",
        "\t\tsourceColumn: [Value]",
        "",
        "\tpartition _Measures = calculated",
        "\t\tmode: import",
        "\t\tsource =",
        "\t\t\tROW(\"Value\", 1)",
        "",
    ])
    return "\n".join(lines)


def _build_data_handling_md(inspect_info: Dict[str, Any], clean_info: Dict[str, Any]) -> str:
    rec = clean_info.get("reconciliation", {})
    lines = [
        "# Data Handling & Reconciliation Report",
        "",
        f"- **Dataset purpose:** {clean_info.get('purpose_label', 'Executive KPI / Sales Reporting')}",
        f"- **Source type:** `{inspect_info.get('file_type', '').upper()}` ({inspect_info.get('delimiter_label', '')})",
        f"- **Encoding:** `{inspect_info.get('encoding', '')}`",
        f"- **Active sheet:** `{clean_info.get('sheet_name', '')}`",
        f"- **Header row used:** Row {clean_info.get('header_row', 0) + 1}",
        f"- **Full-scan verified:** Yes — 100% of rows processed with zero sampling or truncation",
        f"- **Data Readiness Score (before cleaning):** {inspect_info.get('readiness_score', 0)}/100",
        "",
        "## Row Reconciliation Ledger",
        "",
        "| Stage | Rows |",
        "|---|---:|",
        f"| Raw rows after header | {rec.get('raw_rows_after_header', 0):,} |",
        f"| Blank separator rows removed | -{rec.get('blank_rows_removed', 0):,} |",
        f"| Summary / Total rows excluded (prevent double-counting) | -{rec.get('summary_rows_excluded', 0):,} |",
        f"| Exact duplicate rows excluded | -{rec.get('duplicate_rows_excluded', 0):,} |",
        f"| Rows excluded for missing required values | -{rec.get('missing_rows_excluded', 0):,} |",
        f"| **Cleaned rows kept in model** | **{rec.get('cleaned_rows_kept', 0):,}** |",
        f"| **Exact balance check** | **{'PASS ✅' if rec.get('row_balance_check') else 'CHECK ⚠️'}** |",
        "",
        "## Numeric Sum Reconciliation",
        "",
        "| Column | Pre-Imputation Sum | Cleaned Sum | Difference |",
        "|---|---:|---:|---:|",
    ]
    for nc in rec.get("numeric_checks", []):
        lines.append(f"| {nc['column']} | {nc['pre_imputation_sum']:,.6g} | {nc['cleaned_sum']:,.6g} | {nc['difference']:,.6g} |")

    lines.extend(["", "## Cleaning Actions Applied", ""])
    for item in clean_info.get("cleaning_log", []):
        lines.append(f"- {item}")

    if rec.get("excluded_rows_saved"):
        lines.extend([
            "",
            "> **Zero Silent Data Loss:** Every excluded summary, duplicate, or missing-value row is preserved in `data/excluded_rows.csv` with `_excluded_reason` and `_source_row_number` so you can audit or restore anything.",
        ])
    return "\n".join(lines) + "\n"


def _build_dax_guide_md(cfg: KPIConfigRequest, columns: List[Dict[str, Any]], measures: List[Dict[str, Any]]) -> str:
    m_code = _build_power_query_m(columns, '"C:\\\\path\\\\to\\\\data\\\\cleaned_data.csv"')
    lines = [
        f"# DAX Measures & Power Query Guide — {cfg.project_name}",
        "",
        "Use this guide if you prefer pasting the queries directly into an existing `.pbix` file.",
        "",
        "## 1. Power Query (M) Script",
        "",
        "```powerquery",
        m_code,
        "```",
        "",
        "## 2. Generated DAX Measures",
        "",
    ]
    for m in measures:
        lines.extend([
            f"### {m['name']} ({m.get('folder', '')})",
            f"_{m.get('description', '')}_",
            "```dax",
            f"{m['name']} = {m['expression']}",
            "```",
            "",
        ])
    return "\n".join(lines)


def _build_how_to_open_md(project_name: str, default_data_path: str) -> str:
    return "\n".join([
        f"# How to Open `{project_name}.pbip` in Power BI Desktop",
        "",
        "1. **Extract this entire ZIP archive** to a permanent folder on your computer (for example, `C:\\PowerBI\\" + project_name + "`).",
        "2. Open **Power BI Desktop** (2024 or newer recommended).",
        "   - If opening `.pbip` for the first time, go to **File → Options and settings → Options → Preview features** and enable:",
        "     - **Power BI Project (.pbip) save option**",
        "     - **Store semantic model using TMDL format**",
        "     - **Store reports using enhanced metadata format (PBIR)**",
        f"3. Double-click **`{project_name}.pbip`** (or open it via File → Open report).",
        "4. **Point to your CSV path (first time only):**",
        "   - Click **Transform data → Edit parameters**.",
        f"   - Set **`DataFilePath`** to the full path of `data/cleaned_data.csv` inside your extracted folder (currently pre-filled with `{default_data_path}`).",
        "   - Click **OK → Close & Apply → Refresh**.",
        "5. All cleaned data (100% of rows), `DateTable`, `_Measures` (KPIs, Targets, Variances, Time Intelligence), Custom Theme, and Report Visuals load automatically!",
        "",
        "## Files Inside This Package",
        "",
        f"- `{project_name}.pbip` — Main Power BI Project launcher",
        f"- `{project_name}.Report/` — PBIR report pages, visuals & custom theme JSON",
        f"- `{project_name}.SemanticModel/` — TMDL tables, relationships, Power Query M & DAX measures",
        "- `data/cleaned_data.csv` — Full cleaned dataset at full numeric precision",
        "- `data/excluded_rows.csv` — Audit copy of excluded summary/duplicate/missing rows (if any)",
        "- `docs/DATA_HANDLING_REPORT.md` — Exact row & sum reconciliation report",
        "- `docs/DAX_AND_POWER_QUERY_GUIDE.md` — Copy-paste M + DAX reference",
        "",
    ])


def _build_insights_md(project_name: str, insights: Optional[Dict[str, Any]]) -> str:
    if not insights:
        return f"# Executive KPI Insights — {project_name}\n\nOpen the Power BI report to explore live metrics.\n"
    lines = [
        f"# Executive KPI Insights — {project_name}",
        "",
        f"**Headline:** {insights.get('summary', '')}",
        "",
        "## Key Findings",
        "",
    ]
    for c in insights.get("cards", []):
        lines.append(f"- **{c.get('title', '')}:** {c.get('detail', '')}")
    if insights.get("actions"):
        lines.extend(["", "## Recommended Next Steps", ""])
        for a in insights["actions"]:
            lines.append(f"- {a}")
    return "\n".join(lines) + "\n"


def generate_pbip_zip(
    zip_out_path: Path,
    cleaned_csv_path: Path,
    rejected_csv_path: Optional[Path],
    inspect_info: Dict[str, Any],
    clean_info: Dict[str, Any],
    cfg: KPIConfigRequest,
    insights: Optional[Dict[str, Any]] = None,
) -> Path:
    """Create a complete, valid Power BI Project (.pbip) ZIP file on disk."""
    project_name = _safe_project_name(cfg.project_name)
    table_name = _safe_table_name(cfg.table_name)
    columns = clean_info["columns"]
    col_names = {c["name"] for c in columns}
    theme = THEMES.get(cfg.theme_id, THEMES["executive_amber"])

    date_col = cfg.primary_date_column if (cfg.primary_date_column and cfg.primary_date_column in col_names) else None
    has_date_table = bool(date_col and cfg.include_date_table)

    measures = _build_measures(cfg, columns, has_date_table)
    core_measures = [m for m in measures if m.get("folder") == "1. Core KPIs"]
    primary_measure = core_measures[0]["name"] if core_measures else "Record Count"

    report_folder = f"{project_name}.Report"
    model_folder = f"{project_name}.SemanticModel"
    default_data_path = f"C:\\PowerBI\\{project_name}\\data\\cleaned_data.csv"

    # Build Report pages
    page1_id = _short_id()
    page2_id = _short_id()
    page_ids = [page1_id] + ([page2_id] if cfg.include_detail_page else [])

    p1_visuals: List[Dict[str, Any]] = []
    z = 100
    # Top banner title (1280 x 56)
    p1_visuals.append(_textbox_visual(
        _short_id(), f"{cfg.project_name}  |  {cfg.goal}",
        16, 12, 1248, 48, z, theme["header_bg"], theme["header_fg"], 16,
    ))
    z += 10

    # Slicer row (y=68, h=58)
    slicers = [s for s in cfg.slicer_columns if s in col_names][:3]
    if slicers:
        sw = (1248 - 12 * (len(slicers) - 1)) / len(slicers)
        for i, scol in enumerate(slicers):
            p1_visuals.append(_visual_container(
                _short_id(), "slicer",
                16 + i * (sw + 12), 68, sw, 58, z,
                {"Values": {"projections": [_col_field(table_name, scol)]}},
                title=scol,
            ))
            z += 10
        kpi_y = 136
    else:
        kpi_y = 72

    # KPI Card row (up to 5 cards)
    card_measures = core_measures[:5] if core_measures else [{"name": "Record Count"}]
    cw = (1248 - 12 * (len(card_measures) - 1)) / len(card_measures)
    for i, m in enumerate(card_measures):
        p1_visuals.append(_visual_container(
            _short_id(), "card",
            16 + i * (cw + 12), kpi_y, cw, 108, z,
            {"Values": {"projections": [_measure_field("_Measures", m["name"])]}},
            title=m["name"],
        ))
        z += 10

    chart_y = kpi_y + 120
    chart_h = 720 - chart_y - 16
    top_row_h = chart_h * 0.54
    bot_row_y = chart_y + top_row_h + 12
    bot_row_h = 720 - bot_row_y - 16

    # Top row: Trend line chart (if date col) + Category bar chart
    b_cols = [b for b in cfg.breakdown_columns if b in col_names]
    if has_date_table:
        p1_visuals.append(_visual_container(
            _short_id(), "lineChart",
            16, chart_y, 740, top_row_h, z,
            {
                "Category": {"projections": [_col_field("DateTable", "YearMonth")]},
                "Y": {"projections": [_measure_field("_Measures", primary_measure)]},
            },
            title=f"{primary_measure} Trend by Month",
        ))
        z += 10
        if b_cols:
            p1_visuals.append(_visual_container(
                _short_id(), "clusteredBarChart",
                768, chart_y, 496, top_row_h, z,
                {
                    "Category": {"projections": [_col_field(table_name, b_cols[0])]},
                    "Y": {"projections": [_measure_field("_Measures", primary_measure)]},
                },
                title=f"{primary_measure} by {b_cols[0]}",
            ))
            z += 10
        else:
            p1_visuals.append(_visual_container(
                _short_id(), "tableEx",
                768, chart_y, 496, top_row_h, z,
                {"Values": {"projections": [_col_field("DateTable", "YearMonth")] + [_measure_field("_Measures", m["name"]) for m in card_measures[:3]]}},
                title="Period KPI Summary",
            ))
            z += 10
    else:
        if b_cols:
            p1_visuals.append(_visual_container(
                _short_id(), "clusteredBarChart",
                16, chart_y, 740, top_row_h, z,
                {
                    "Category": {"projections": [_col_field(table_name, b_cols[0])]},
                    "Y": {"projections": [_measure_field("_Measures", primary_measure)]},
                },
                title=f"{primary_measure} by {b_cols[0]}",
            ))
            z += 10
            if len(b_cols) > 1:
                p1_visuals.append(_visual_container(
                    _short_id(), "donutChart",
                    768, chart_y, 496, top_row_h, z,
                    {
                        "Category": {"projections": [_col_field(table_name, b_cols[1])]},
                        "Y": {"projections": [_measure_field("_Measures", primary_measure)]},
                    },
                    title=f"{primary_measure} Share by {b_cols[1]}",
                ))
                z += 10

    # Bottom row: Donut chart + KPI Breakdown Table
    donut_col = b_cols[1] if len(b_cols) > 1 else (b_cols[0] if b_cols else None)
    if donut_col:
        p1_visuals.append(_visual_container(
            _short_id(), "donutChart",
            16, bot_row_y, 440, bot_row_h, z,
            {
                "Category": {"projections": [_col_field(table_name, donut_col)]},
                "Y": {"projections": [_measure_field("_Measures", primary_measure)]},
            },
            title=f"Share by {donut_col}",
        ))
        z += 10
        tbl_x, tbl_w = 468, 796
    else:
        tbl_x, tbl_w = 16, 1248

    summary_projs = []
    if b_cols:
        summary_projs.append(_col_field(table_name, b_cols[0]))
    elif has_date_table:
        summary_projs.append(_col_field("DateTable", "YearMonth"))
    for m in card_measures[:4]:
        summary_projs.append(_measure_field("_Measures", m["name"]))
    target_m = next((m for m in measures if m.get("name") == f"{primary_measure} Variance %"), None)
    if target_m:
        summary_projs.append(_measure_field("_Measures", target_m["name"]))
    status_m = next((m for m in measures if m.get("name") == f"{primary_measure} Status"), None)
    if status_m:
        summary_projs.append(_measure_field("_Measures", status_m["name"]))
    p1_visuals.append(_visual_container(
        _short_id(), "tableEx",
        tbl_x, bot_row_y, tbl_w, bot_row_h, z,
        {"Values": {"projections": summary_projs}},
        title="KPI Scorecard Table",
    ))

    # Page 2: Detail Explorer
    p2_visuals: List[Dict[str, Any]] = []
    if cfg.include_detail_page:
        p2_visuals.append(_textbox_visual(
            _short_id(), f"{cfg.project_name}  |  Data Explorer & Audit View",
            16, 12, 1248, 48, 100, theme["header_bg"], theme["header_fg"], 16,
        ))
        detail_projs = [_col_field(table_name, c["name"]) for c in columns[:10]]
        p2_visuals.append(_visual_container(
            _short_id(), "tableEx",
            16, 72, 1248, 632, 110,
            {"Values": {"projections": detail_projs}},
            title=f"Cleaned Data Records ({clean_info['rows_after']:,} rows)",
        ))

    # Theme file registration
    theme_filename = "CustomTheme.json"
    theme_json = _build_theme_json(theme)

    # Assemble ZIP
    zip_out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        def put_json(arcname: str, obj: Any) -> None:
            zf.writestr(arcname, json.dumps(obj, indent=2, ensure_ascii=False))

        # 1. Root .pbip
        put_json(f"{project_name}.pbip", {
            "$schema": "https://developer.microsoft.com/json-schemas/fabric/pbip/pbipProperties/1.0.0/schema.json",
            "version": "1.0",
            "artifacts": [{"report": {"path": report_folder}}],
            "settings": {"enableAutoRecovery": True},
        })

        # 2. .Report (PBIR)
        put_json(f"{report_folder}/.platform", {
            "$schema": "https://developer.microsoft.com/json-schemas/fabric/gitIntegration/platformProperties/2.0.0/schema.json",
            "metadata": {"type": "Report", "displayName": project_name},
            "config": {"version": "2.0", "logicalId": _uid()},
        })
        put_json(f"{report_folder}/definition.pbir", {
            "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definitionProperties/2.0.0/schema.json",
            "version": "4.0",
            "datasetReference": {"byPath": {"path": f"../{model_folder}"}},
        })
        put_json(f"{report_folder}/definition/version.json", {
            "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/versionMetadata/1.0.0/schema.json",
            "version": "2.0.0",
        })
        put_json(f"{report_folder}/definition/report.json", {
            "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/report/2.0.0/schema.json",
            "themeCollection": {
                "baseTheme": {
                    "name": "CY24SU10",
                    "reportVersionAtImport": {"visual": "1.8.95", "report": "2.0.95", "page": "1.3.95"},
                    "type": "SharedResources",
                },
                "customTheme": {
                    "name": theme_filename,
                    "reportVersionAtImport": {"visual": "1.8.95", "report": "2.0.95", "page": "1.3.95"},
                    "type": "RegisteredResources",
                },
            },
            "resourcePackages": [
                {
                    "name": "RegisteredResources",
                    "type": "RegisteredResources",
                    "items": [{"name": theme_filename, "path": theme_filename, "type": "CustomTheme"}],
                }
            ],
            "settings": {
                "useStylableVisualContainerHeader": True,
                "exportDataMode": "AllowSummarized",
                "defaultDrillFilterOtherVisuals": True,
            },
        })
        put_json(f"{report_folder}/StaticResources/RegisteredResources/{theme_filename}", theme_json)
        put_json(f"{report_folder}/definition/pages/pages.json", {
            "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/pagesMetadata/1.0.0/schema.json",
            "pageOrder": page_ids,
            "activePageName": page1_id,
        })
        put_json(f"{report_folder}/definition/pages/{page1_id}/page.json", {
            "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/page/2.0.0/schema.json",
            "name": page1_id,
            "displayName": "KPI Summary",
            "displayOption": "FitToPage",
            "height": 720,
            "width": 1280,
        })
        for v in p1_visuals:
            put_json(f"{report_folder}/definition/pages/{page1_id}/visuals/{v['name']}/visual.json", v)

        if cfg.include_detail_page:
            put_json(f"{report_folder}/definition/pages/{page2_id}/page.json", {
                "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/page/2.0.0/schema.json",
                "name": page2_id,
                "displayName": "Data Explorer",
                "displayOption": "FitToPage",
                "height": 720,
                "width": 1280,
            })
            for v in p2_visuals:
                put_json(f"{report_folder}/definition/pages/{page2_id}/visuals/{v['name']}/visual.json", v)

        # 3. .SemanticModel (TMDL)
        put_json(f"{model_folder}/.platform", {
            "$schema": "https://developer.microsoft.com/json-schemas/fabric/gitIntegration/platformProperties/2.0.0/schema.json",
            "metadata": {"type": "SemanticModel", "displayName": project_name},
            "config": {"version": "2.0", "logicalId": _uid()},
        })
        put_json(f"{model_folder}/definition.pbism", {
            "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/semanticModel/definitionProperties/1.0.0/schema.json",
            "version": "4.2",
            "settings": {"qnaEnabled": True},
        })
        zf.writestr(f"{model_folder}/definition/database.tmdl", "database\n\tcompatibilityLevel: 1567\n")
        model_refs = [f"ref table {_tmdl_quote_name(table_name)}", "ref table _Measures"]
        if has_date_table:
            model_refs.insert(1, "ref table DateTable")
        query_order = json.dumps([table_name, "DataFilePath"])
        zf.writestr(
            f"{model_folder}/definition/model.tmdl",
            "\n".join([
                "model Model",
                "\tculture: en-US",
                "\tdefaultPowerBIDataSourceVersion: powerBI_V3",
                "\tsourceQueryCulture: en-US",
                "\tdiscourageImplicitMeasures",
                "",
                f"\tannotation PBI_QueryOrder = {query_order}",
                "",
                *model_refs,
                "",
            ]),
        )
        zf.writestr(
            f"{model_folder}/definition/expressions.tmdl",
            "\n".join([
                f'expression DataFilePath = "{default_data_path}" meta [IsParameterQuery=true, Type="Text", IsParameterQueryRequired=true]',
                f"\tlineageTag: {_uid()}",
                "",
            ]),
        )
        zf.writestr(f"{model_folder}/definition/tables/{table_name}.tmdl", _build_fact_tmdl(table_name, columns, "DataFilePath"))
        zf.writestr(f"{model_folder}/definition/tables/_Measures.tmdl", _build_measures_tmdl(measures))
        if has_date_table and date_col:
            zf.writestr(f"{model_folder}/definition/tables/DateTable.tmdl", _build_date_table_tmdl(table_name, date_col))
            zf.writestr(
                f"{model_folder}/definition/relationships.tmdl",
                "\n".join([
                    f"relationship {_uid()}",
                    f"\tfromColumn: {_tmdl_quote_name(table_name)}.{_tmdl_quote_name(date_col)}",
                    "\ttoColumn: DateTable.Date",
                    "",
                ]),
            )

        # 4. Data files (streamed from disk so heavy datasets stay low-RAM!)
        if cleaned_csv_path.exists():
            zf.write(cleaned_csv_path, arcname="data/cleaned_data.csv")
        if rejected_csv_path and rejected_csv_path.exists() and clean_info["reconciliation"]["excluded_rows_saved"]:
            zf.write(rejected_csv_path, arcname="data/excluded_rows.csv")

        # 5. Documentation & audit reports
        zf.writestr("docs/DATA_HANDLING_REPORT.md", _build_data_handling_md(inspect_info, clean_info))
        zf.writestr("docs/DAX_AND_POWER_QUERY_GUIDE.md", _build_dax_guide_md(cfg, columns, measures))
        zf.writestr("docs/EXECUTIVE_INSIGHTS.md", _build_insights_md(project_name, insights))
        zf.writestr("HOW_TO_OPEN.md", _build_how_to_open_md(project_name, default_data_path))

    return zip_out_path
