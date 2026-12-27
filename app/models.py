"""Pydantic models for PowerBI KPI Maker API requests and responses."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field


SemanticType = Literal[
    "currency",
    "percentage",
    "integer",
    "decimal",
    "date",
    "datetime",
    "boolean",
    "identifier",
    "category",
    "text",
]

MissingStrategy = Literal["keep_null", "fill_zero", "fill_mean", "fill_median", "fill_unknown", "drop_row"]


class ColumnCleaningRule(BaseModel):
    original_name: str
    clean_name: Optional[str] = None
    include: bool = True
    target_type: Optional[SemanticType] = None
    missing_strategy: MissingStrategy = "keep_null"
    forward_fill: bool = False


class CleaningConfig(BaseModel):
    sheet_name: Optional[str] = None
    header_row: Optional[int] = None  # 0-based row index in raw sheet
    purpose: str = "kpi_reporting"
    trim_whitespace: bool = True
    normalize_null_tokens: bool = True
    remove_duplicates: bool = True
    exclude_summary_rows: bool = True
    unmerge_forward_fill: bool = True
    strip_currency_symbols: bool = True
    invalid_contact_action: Literal["keep_and_flag", "null_invalid", "leave_as_is"] = "keep_and_flag"
    column_rules: List[ColumnCleaningRule] = Field(default_factory=list)


class KPIItem(BaseModel):
    id: str
    name: str
    description: str = ""
    source_column: Optional[str] = None
    secondary_column: Optional[str] = None  # For ratio/percentage KPIs
    aggregation: Literal["SUM", "AVG", "COUNT", "DISTINCTCOUNT", "MIN", "MAX", "RATIO", "PCT_CHANGE"] = "SUM"
    format_type: Literal["currency", "number", "integer", "percentage"] = "number"
    currency_symbol: str = "$"
    target_value: Optional[float] = None
    target_column: Optional[str] = None
    polarity: Literal["higher_better", "lower_better"] = "higher_better"
    time_comparison: Literal["none", "prior_period", "yoy", "mom", "qoq"] = "none"
    enabled: bool = True
    is_custom: bool = False
    dax_hint: Optional[str] = None
    importance_score: Optional[int] = None
    priority: Optional[Literal["essential", "recommended", "optional"]] = None
    why_suggested: Optional[str] = None
    learned_signal: Optional[str] = None


class IntentParseRequest(BaseModel):
    session_id: str
    prompt: str


class KPIConfigRequest(BaseModel):
    session_id: str
    project_name: str = "KPI Dashboard"
    table_name: str = "Data"
    goal: str = "Executive KPI Overview"
    user_prompt: str = ""
    primary_date_column: Optional[str] = None
    breakdown_columns: List[str] = Field(default_factory=list)
    slicer_columns: List[str] = Field(default_factory=list)
    time_grain: Literal["year", "quarter", "month", "week", "day"] = "month"
    theme_id: str = "executive_amber"
    top_n: int = 8
    kpis: List[KPIItem] = Field(default_factory=list)
    include_detail_page: bool = True
    include_date_table: bool = True
