"""Domain-aware data quality validators, cleaners & missing-value advisors.

Handles real-world contact, location, and null-value issues WITHOUT silently
losing data or fabricating fake values:
- Pincodes / ZIP / Postal codes (India 6-digit, US 5/9-digit, international, float `.0` fix, dummy detection)
- Phone numbers (float `.0` fix, scientific-notation loss detection, `+` preservation, length & dummy checks)
- Addresses (whitespace/newline/comma cleanup, junk placeholders, too-short/incomplete detection)
- Emails (lowercase/trim, RFC-like format check, placeholder detection)
- Smart missing-value strategy recommendations per column role, null %, and distribution.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

PIN_NAME_RE = re.compile(r"(pin.?code|postal|zip.?code|\bzip\b|\bpin\b)", re.IGNORECASE)
PHONE_NAME_RE = re.compile(r"(phone|mobile|contact.?no|tel|telephone|whatsapp|cell|fax|mob.?no|ph.?no)", re.IGNORECASE)
ADDRESS_NAME_RE = re.compile(r"(address|addr|street|locality|location|billing.?addr|shipping.?addr|residence)", re.IGNORECASE)
EMAIL_NAME_RE = re.compile(r"(e-?mail|mail.?id)", re.IGNORECASE)

JUNK_PLACEHOLDERS = {
    "test", "testing", "asdf", "asd", "qwerty", "xxx", "xxxx", "abc", "xyz",
    "same", "same as above", "not available", "not provided", "no address",
    "none", "nil", "na", "n/a", "unknown", "tbd", "temp", "dummy", "sample", "dot", ".", "..", "-", "--",
}

DUMMY_DIGITS = {
    "00000", "11111", "99999", "12345",
    "000000", "111111", "222222", "333333", "444444", "555555", "666666", "777777", "888888", "999999",
    "123456", "654321",
    "0000000000", "1111111111", "9999999999", "1234567890", "0123456789", "9876543210",
}

SCI_NOT_RE = re.compile(r"^\d+(\.\d+)?[eE][+-]?\d+$")
FLOAT_ZERO_RE = re.compile(r"^([+\-]?\d+)\.0+$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
ALNUM_POSTAL_RE = re.compile(r"^[A-Z0-9][A-Z0-9 \-]{2,9}[A-Z0-9]$", re.IGNORECASE)
DISCOUNT_OPT_RE = re.compile(r"(discount|bonus|commission|refund|return|penalty|fine|tip|tax|fee|shipping|coupon|rebate)", re.IGNORECASE)


def detect_special_role(col_name: str) -> Optional[str]:
    """Identify contact/location columns by name so we apply exact domain rules."""
    if EMAIL_NAME_RE.search(col_name):
        return "email"
    if PIN_NAME_RE.search(col_name):
        return "pincode"
    if PHONE_NAME_RE.search(col_name):
        return "phone"
    if ADDRESS_NAME_RE.search(col_name):
        return "address"
    return None


def _all_same_char(s: str) -> bool:
    return len(s) >= 4 and len(set(s)) == 1


def validate_and_clean_pincode(raw: str) -> Tuple[str, str]:
    """Return (cleaned_value, status) where status is 'valid', 'dummy', 'invalid', or 'empty'."""
    s = (raw or "").strip()
    if not s:
        return "", "empty"
    if s.lower() in JUNK_PLACEHOLDERS:
        return s, "invalid"

    # Fix Excel numeric float suffix like "560001.0"
    m_fz = FLOAT_ZERO_RE.match(s)
    if m_fz:
        s = m_fz.group(1)

    # Reject scientific notation corruption
    if SCI_NOT_RE.match(s):
        return s, "invalid"

    compact = re.sub(r"\s+", " ", s).strip()
    digits_only = re.sub(r"[\s\-]", "", compact)

    # Purely numeric postal codes (India 6-digit, US 5/9-digit, EU 4-5 digit, etc.)
    if digits_only.isdigit():
        if digits_only in DUMMY_DIGITS or _all_same_char(digits_only):
            return compact, "dummy"
        # Indian 6-digit PIN (cannot start with 0)
        if len(digits_only) == 6:
            return (digits_only, "valid") if digits_only[0] != "0" else (digits_only, "invalid")
        # US ZIP (5 digits or ZIP+4)
        if len(digits_only) == 5:
            return digits_only, "valid"
        if len(digits_only) == 9:
            return (f"{digits_only[:5]}-{digits_only[5:]}", "valid")
        # Other numeric international postal codes (4 digits e.g. AU/CH/BE)
        if len(digits_only) == 4:
            return digits_only, "valid"
        return compact, "invalid"

    # Alphanumeric postal codes (UK e.g. "SW1A 1AA", Canada "K1A 0B1")
    if ALNUM_POSTAL_RE.match(compact) and any(ch.isdigit() for ch in compact) and any(ch.isalpha() for ch in compact):
        return compact.upper(), "valid"

    return compact, "invalid"


def validate_and_clean_phone(raw: str) -> Tuple[str, str]:
    """Return (cleaned_value, status): 'valid', 'sci_corrupted', 'dummy', 'invalid', or 'empty'."""
    s = (raw or "").strip()
    if not s:
        return "", "empty"
    if s.lower() in JUNK_PLACEHOLDERS:
        return s, "invalid"

    # Excel sometimes saves long phone numbers as scientific notation (e.g. 9.87654E+09)
    # That permanently drops trailing digits! Flag loudly instead of pretending it's valid.
    if SCI_NOT_RE.match(s):
        return s, "sci_corrupted"

    # Strip Excel numeric float suffix like "9876543210.0"
    m_fz = FLOAT_ZERO_RE.match(s)
    if m_fz:
        s = m_fz.group(1)

    has_plus = s.startswith("+")
    # Remove extension noise for digit counting but preserve cleaned core
    digits = re.sub(r"\D", "", s)
    if not digits:
        return s, "invalid"

    # Check dummy / repeating digits
    tail10 = digits[-10:] if len(digits) >= 10 else digits
    if digits in DUMMY_DIGITS or tail10 in DUMMY_DIGITS or _all_same_char(digits) or _all_same_char(tail10):
        return (("+" + digits) if has_plus else digits), "dummy"

    # Check valid E.164 international phone range (7..15 digits)
    if len(digits) < 7 or len(digits) > 15:
        return (("+" + digits) if has_plus else digits), "invalid"

    # Indian mobile normalization hint: +91XXXXXXXXXX (12 digits) must have 6-9 after 91
    if len(digits) == 12 and digits.startswith("91") and digits[2] not in "6789":
        return "+" + digits, "invalid"

    # Format cleanly keeping leading '+' when present
    cleaned = ("+" + digits) if has_plus else digits
    return cleaned, "valid"


def validate_and_clean_address(raw: str) -> Tuple[str, str]:
    """Return (cleaned_value, status): 'valid', 'junk', 'incomplete', or 'empty'."""
    s = re.sub(r"[\r\n\t]+", ", ", raw or "")
    s = re.sub(r"\s*,\s*,+", ", ", s)
    s = re.sub(r"\s+", " ", s).strip(" ,")
    if not s:
        return "", "empty"
    if s.lower() in JUNK_PLACEHOLDERS:
        return s, "junk"
    # Too short or purely numeric/punctuation
    alnum = re.sub(r"[^A-Za-z0-9]", "", s)
    if len(alnum) < 6 or alnum.isdigit() or _all_same_char(alnum.lower()):
        return s, "incomplete"
    return s, "valid"


def validate_and_clean_email(raw: str) -> Tuple[str, str]:
    """Return (cleaned_value, status): 'valid', 'dummy', 'invalid', or 'empty'."""
    s = (raw or "").strip().lower()
    if not s:
        return "", "empty"
    if s in JUNK_PLACEHOLDERS:
        return s, "invalid"
    if not EMAIL_RE.match(s):
        return s, "invalid"
    local, _, domain = s.partition("@")
    if domain in ("test.com", "example.com", "fake.com", "abc.com", "mail.com") and local in ("test", "abc", "fake", "na", "noreply", "dummy"):
        return s, "dummy"
    return s, "valid"


def validate_special_value(role: str, raw: str) -> Tuple[str, str]:
    if role == "pincode":
        return validate_and_clean_pincode(raw)
    if role == "phone":
        return validate_and_clean_phone(raw)
    if role == "address":
        return validate_and_clean_address(raw)
    if role == "email":
        return validate_and_clean_email(raw)
    return (raw or "").strip(), "valid"


def recommend_missing_strategy(
    col_name: str,
    sem_type: str,
    special_role: Optional[str],
    null_pct: float,
    stats: Dict[str, Any],
) -> Tuple[str, str]:
    """Recommend the best, data-safe missing-value strategy and explain WHY."""
    if null_pct == 0:
        return "keep_null", "No missing values detected."

    if special_role in ("pincode", "phone", "address", "email"):
        return (
            "keep_null",
            f"Never fabricate/impute {special_role} values — keep as null (or review raw rows) to protect accuracy.",
        )
    if sem_type == "identifier":
        return "keep_null", "Identifiers/IDs must never be averaged or filled with 0 — keep null or investigate missing keys."
    if sem_type in ("date", "datetime"):
        return "keep_null", "Dates should not be guessed — keep null so time-trend charts don't show fake spikes."
    if sem_type == "boolean":
        return "keep_null", "Keep null unless blank explicitly means False/No in your source system."
    if sem_type == "category":
        return "fill_unknown", "Group blanks into 'Unknown' so Power BI slicers/charts don't hide missing segments."
    if sem_type == "text":
        return "keep_null", "Free text is safest kept null (or 'Unknown' if used as a label)."

    # Numeric columns (currency, decimal, integer, percentage)
    if null_pct >= 50:
        return "keep_null", f"{null_pct}% missing — too sparse to impute safely; keep null or exclude this column."
    if DISCOUNT_OPT_RE.search(col_name):
        return "fill_zero", f"Optional/additive field ('{col_name}') — blank usually means 0 (verify before applying)."
    if stats and stats.get("min") is not None and stats.get("mean") is not None and stats.get("median") is not None:
        mean_v = abs(float(stats["mean"]))
        med_v = abs(float(stats["median"]))
        if med_v > 0 and (mean_v / med_v > 1.25 or med_v / max(mean_v, 1e-9) > 1.25):
            return "fill_median", "Distribution looks skewed/has outliers — median is safer than mean (or keep null to avoid bias)."
    return "keep_null", "Keeping null avoids biasing KPI totals/averages (use Fill Mean/Median only if required)."


PURPOSE_PROFILES: Dict[str, Dict[str, Any]] = {
    "kpi_reporting": {
        "id": "kpi_reporting",
        "label": "Executive KPI / Sales Reporting",
        "icon": "📊",
        "desc": "Accurate totals, targets, variances & trends",
        "default_goal": "Executive Performance Overview",
        "rule_note": "Excludes Total/Subtotal rows (prevents double-counting), removes exact duplicates (saved to excluded_rows.csv), keeps full numeric precision, and flags invalid contacts.",
        "defaults": {
            "exclude_summary_rows": True,
            "remove_duplicates": True,
            "unmerge_forward_fill": True,
            "trim_whitespace": True,
            "normalize_null_tokens": True,
            "strip_currency_symbols": True,
            "invalid_contact_action": "keep_and_flag",
        },
        "prefer_impute_numeric": False,
        "prefer_fill_unknown_cat": False,
    },
    "financial_audit": {
        "id": "financial_audit",
        "label": "Financial / Audit / Accounting",
        "icon": "🧾",
        "desc": "Strict reconciliation — never drop valid repeated charges",
        "default_goal": "Target vs. Actual Tracking",
        "rule_note": "KEEPS exact duplicate rows (identical transactions can be legitimate!), excludes subtotal/total rows, NEVER imputes missing money (keeps true nulls), and keeps full precision.",
        "defaults": {
            "exclude_summary_rows": True,
            "remove_duplicates": False,
            "unmerge_forward_fill": True,
            "trim_whitespace": True,
            "normalize_null_tokens": True,
            "strip_currency_symbols": True,
            "invalid_contact_action": "keep_and_flag",
        },
        "prefer_impute_numeric": False,
        "prefer_fill_unknown_cat": False,
    },
    "crm_contacts": {
        "id": "crm_contacts",
        "label": "Customer / CRM / Contact List",
        "icon": "📇",
        "desc": "Prioritizes valid phones, emails, PINs & addresses",
        "default_goal": "Segment / Category Comparison",
        "rule_note": "Deduplicates repeated records, flags every invalid/dummy PIN, phone, email & address with companion Status columns (zero data loss!), and never fabricates missing contacts.",
        "defaults": {
            "exclude_summary_rows": True,
            "remove_duplicates": True,
            "unmerge_forward_fill": True,
            "trim_whitespace": True,
            "normalize_null_tokens": True,
            "strip_currency_symbols": True,
            "invalid_contact_action": "keep_and_flag",
        },
        "prefer_impute_numeric": False,
        "prefer_fill_unknown_cat": True,
    },
    "time_series": {
        "id": "time_series",
        "label": "Trend / Time-Series Analysis",
        "icon": "📈",
        "desc": "Preserves exact dates, gaps & seasonality",
        "default_goal": "Growth & Trend Monitoring",
        "rule_note": "Excludes Total rows, removes duplicates, preserves missing dates/values as null (never invents fake dates or zero spikes!), and enables DAX DateTable.",
        "defaults": {
            "exclude_summary_rows": True,
            "remove_duplicates": True,
            "unmerge_forward_fill": True,
            "trim_whitespace": True,
            "normalize_null_tokens": True,
            "strip_currency_symbols": True,
            "invalid_contact_action": "keep_and_flag",
        },
        "prefer_impute_numeric": False,
        "prefer_fill_unknown_cat": False,
    },
    "operations_sla": {
        "id": "operations_sla",
        "label": "Operations / Support / SLA",
        "icon": "⚙️",
        "desc": "Tracks tickets, delays, errors & efficiency risks",
        "default_goal": "Efficiency, Cost & Risk Alerts",
        "rule_note": "Excludes summary rows, removes exact duplicates, groups blank categories as 'Unknown', flags invalid contacts/IDs, and highlights lower-is-better risk metrics.",
        "defaults": {
            "exclude_summary_rows": True,
            "remove_duplicates": True,
            "unmerge_forward_fill": True,
            "trim_whitespace": True,
            "normalize_null_tokens": True,
            "strip_currency_symbols": True,
            "invalid_contact_action": "keep_and_flag",
        },
        "prefer_impute_numeric": False,
        "prefer_fill_unknown_cat": True,
    },
    "ml_analytics": {
        "id": "ml_analytics",
        "label": "Analytics / Statistical Modeling",
        "icon": "🧪",
        "desc": "Balances completeness, skew, outliers & redundancy",
        "default_goal": "Executive Performance Overview",
        "rule_note": "Excludes Total rows, removes exact duplicates, recommends median imputation on skewed numerics and 'Unknown' for missing categories while flagging redundant columns.",
        "defaults": {
            "exclude_summary_rows": True,
            "remove_duplicates": True,
            "unmerge_forward_fill": True,
            "trim_whitespace": True,
            "normalize_null_tokens": True,
            "strip_currency_symbols": True,
            "invalid_contact_action": "null_invalid",
        },
        "prefer_impute_numeric": True,
        "prefer_fill_unknown_cat": True,
    },
}


def recommend_purpose(columns: List[Dict[str, Any]]) -> Tuple[str, str]:
    """Suggest the best-fit dataset purpose based on actual column roles & names."""
    names = " ".join(c.get("original_name", "").lower() for c in columns)
    special_roles = {c.get("special_role") for c in columns if c.get("special_role")}
    has_date = any(c.get("detected_type") in ("date", "datetime") for c in columns)

    if len(special_roles & {"pincode", "phone", "address", "email"}) >= 2:
        return "crm_contacts", "Multiple contact/location columns detected (PIN/Phone/Address/Email)."
    if any(k in names for k in ("ledger", "debit", "credit", "journal", "audit", "balance", "invoice", "gl_code")):
        return "financial_audit", "Accounting/transaction-style columns detected — keeping potential legitimate duplicate charges safe."
    if any(k in names for k in ("ticket", "sla", "resolution", "delay", "downtime", "defect", "incident", "shipment")):
        return "operations_sla", "Operational/SLA tracking columns detected."
    if has_date and any(k in names for k in ("revenue", "sales", "target", "budget", "profit", "gmv", "arr", "mrr")):
        return "kpi_reporting", "Date, revenue/performance, and benchmark columns detected."
    if has_date:
        return "time_series", "Date column detected without explicit finance/CRM schema — time-series rules recommended."
    return "kpi_reporting", "Standard KPI reporting defaults recommended."
