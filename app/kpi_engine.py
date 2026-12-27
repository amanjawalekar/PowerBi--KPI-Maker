"""Stage 2: Contextual KPI discovery, user intent questions & full-dataset SQLite preview engine.

Never ignores rows: every preview KPI, delta, chart, and table query executes directly
against the cleaned session SQLite database containing 100% of kept rows.
"""

from __future__ import annotations

import datetime as dt
import math
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.accelerator import detect_hardware, vectorized_correlation_matrix
from app.models import KPIConfigRequest, KPIItem

THEMES: Dict[str, Dict[str, Any]] = {
    "executive_amber": {
        "id": "executive_amber",
        "name": "Power BI Executive",
        "description": "Warm slate & signature Power BI gold/amber accents",
        "bg": "#F4F6F9",
        "card_bg": "#FFFFFF",
        "header_bg": "#111827",
        "header_fg": "#FFFFFF",
        "text": "#0F172A",
        "muted": "#64748B",
        "primary": "#F2C811",
        "palette": ["#1E3A5F", "#E69F00", "#009E73", "#D55E00", "#56B4E9", "#8B5CF6", "#EC4899", "#64748B"],
        "good": "#059669",
        "bad": "#DC2626",
        "neutral": "#D97706",
    },
    "ocean_slate": {
        "id": "ocean_slate",
        "name": "Ocean Slate",
        "description": "Crisp corporate navy, teal & sky palette",
        "bg": "#F1F5F9",
        "card_bg": "#FFFFFF",
        "header_bg": "#0F2942",
        "header_fg": "#FFFFFF",
        "text": "#0F172A",
        "muted": "#475569",
        "primary": "#0284C7",
        "palette": ["#0284C7", "#0F766E", "#6366F1", "#F59E0B", "#E11D48", "#38BDF8", "#10B981", "#64748B"],
        "good": "#059669",
        "bad": "#E11D48",
        "neutral": "#D97706",
    },
    "emerald_finance": {
        "id": "emerald_finance",
        "name": "Emerald Finance",
        "description": "Boardroom emerald, charcoal & muted bronze",
        "bg": "#F3F6F4",
        "card_bg": "#FFFFFF",
        "header_bg": "#0F2A22",
        "header_fg": "#FFFFFF",
        "text": "#111827",
        "muted": "#4B5563",
        "primary": "#059669",
        "palette": ["#059669", "#0D9488", "#1F2937", "#D97706", "#2563EB", "#84CC16", "#DC2626", "#6B7280"],
        "good": "#059669",
        "bad": "#DC2626",
        "neutral": "#D97706",
    },
    "midnight_dark": {
        "id": "midnight_dark",
        "name": "Midnight Studio",
        "description": "High-contrast dark executive theme",
        "bg": "#0B1120",
        "card_bg": "#111827",
        "header_bg": "#070B14",
        "header_fg": "#F8FAFC",
        "text": "#F1F5F9",
        "muted": "#94A3B8",
        "primary": "#F59E0B",
        "palette": ["#F59E0B", "#38BDF8", "#34D399", "#A78BFA", "#FB7185", "#FBBF24", "#2DD4BF", "#94A3B8"],
        "good": "#34D399",
        "bad": "#FB7185",
        "neutral": "#FBBF24",
    },
}

LOWER_BETTER_RE = re.compile(
    r"(cost|expense|loss|refund|return|churn|cancel|defect|error|fail|delay|latency|bounce|complaint|ticket|overdue|debt|burn|variance|spend|discount|shrink)",
    re.IGNORECASE,
)
TARGET_RE = re.compile(r"(target|budget|goal|quota|plan|forecast|benchmark)", re.IGNORECASE)
REVENUE_RE = re.compile(r"(revenue|sales|amount|gmv|income|turnover|total.?price|order.?value|arr|mrr|billing)", re.IGNORECASE)
PROFIT_RE = re.compile(r"(profit|margin|ebitda|net.?income|gross.?margin|earnings)", re.IGNORECASE)
COST_RE = re.compile(r"(cost|expense|cogs|spend|fee)", re.IGNORECASE)
QTY_RE = re.compile(r"(qty|quantity|units?|volume|items?|count|sessions?|visits?|leads?|clicks?|impressions?|orders?)", re.I)


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _safe_dax_col(table: str, col: str) -> str:
    t = table.replace("'", "''")
    c = col.replace("]", "]]")
    return f"'{t}'[{c}]"


def _detect_domain(columns: List[Dict[str, Any]]) -> str:
    joined = " ".join(c["name"].lower() for c in columns)
    scores = {
        "Sales & Revenue": sum(1 for k in ("revenue", "sales", "order", "region", "product", "customer", "discount", "quota", "deal") if k in joined),
        "Finance & P&L": sum(1 for k in ("profit", "margin", "cost", "expense", "budget", "actual", "ebitda", "cash", "ledger", "invoice", "tax") if k in joined),
        "Marketing & Growth": sum(1 for k in ("campaign", "channel", "click", "impression", "lead", "conversion", "ctr", "cpc", "roas", "spend", "session") if k in joined),
        "HR & Workforce": sum(1 for k in ("employee", "salary", "headcount", "department", "attrition", "hire", "tenure", "performance", "leave") if k in joined),
        "Operations & Support": sum(1 for k in ("ticket", "sla", "resolution", "delay", "shipment", "warehouse", "inventory", "defect", "downtime", "utilization") if k in joined),
        "E-commerce": sum(1 for k in ("sku", "cart", "checkout", "refund", "shipping", "aov", "store", "order", "category", "customer") if k in joined),
    }
    best = max(scores.items(), key=lambda kv: kv[1])
    return best[0] if best[1] >= 2 else "General Analytics"


def _find_matching_target(col_name: str, target_cols: List[Dict[str, Any]]) -> Optional[str]:
    low = col_name.lower()
    # Direct substring match
    for tc in target_cols:
        tlow = tc["name"].lower()
        base_col = re.sub(r"\b(actual|total|gross|net)\b", "", low).strip()
        base_t = re.sub(r"\b(target|budget|goal|quota|plan|forecast|benchmark)\b", "", tlow).strip()
        if base_col and base_t and (base_col in base_t or base_t in base_col):
            return tc["name"]
    if len(target_cols) == 1 and REVENUE_RE.search(col_name):
        return target_cols[0]["name"]
    return None


def _analyze_numeric_column(cur: sqlite3.Cursor, col_name: str, total_rows: int) -> Dict[str, Any]:
    """Exact single-pass SQLite statistical profile over 100% of rows."""
    qc = _quote_ident(col_name)
    cnt, sm, sum_sq, mn, mx, neg_cnt, zero_cnt = cur.execute(
        f"SELECT COUNT({qc}), COALESCE(SUM({qc}), 0), COALESCE(SUM(CAST({qc} AS REAL) * CAST({qc} AS REAL)), 0), "
        f"MIN({qc}), MAX({qc}), "
        f"COALESCE(SUM(CASE WHEN {qc} < 0 THEN 1 ELSE 0 END), 0), "
        f"COALESCE(SUM(CASE WHEN {qc} = 0 THEN 1 ELSE 0 END), 0) "
        f"FROM data"
    ).fetchone()
    if not cnt:
        return {"count": 0, "completeness": 0.0, "sum": 0.0, "mean": 0.0, "std": 0.0, "cv": 0.0, "min": None, "max": None, "neg_count": 0, "zero_count": 0}
    mean = float(sm) / cnt
    var = max(0.0, (float(sum_sq) / cnt) - (mean * mean))
    std = math.sqrt(var)
    cv = (std / abs(mean)) if abs(mean) > 1e-12 else 0.0
    return {
        "count": cnt,
        "completeness": cnt / max(1, total_rows),
        "sum": float(sm),
        "mean": mean,
        "std": std,
        "cv": cv,
        "min": float(mn) if mn is not None else None,
        "max": float(mx) if mx is not None else None,
        "neg_count": int(neg_cnt or 0),
        "zero_count": int(zero_cnt or 0),
    }


def _compute_pair_correlation(cur: sqlite3.Cursor, col_a: str, col_b: str) -> Dict[str, Any]:
    """Exact single-pass Pearson correlation + containment ratio between two numeric columns."""
    qa, qb = _quote_ident(col_a), _quote_ident(col_b)
    n, sx, sy, sxx, syy, sxy, a_le_b = cur.execute(
        f"SELECT COUNT(*), COALESCE(SUM({qa}), 0), COALESCE(SUM({qb}), 0), "
        f"COALESCE(SUM(CAST({qa} AS REAL)*CAST({qa} AS REAL)), 0), "
        f"COALESCE(SUM(CAST({qb} AS REAL)*CAST({qb} AS REAL)), 0), "
        f"COALESCE(SUM(CAST({qa} AS REAL)*CAST({qb} AS REAL)), 0), "
        f"COALESCE(SUM(CASE WHEN ABS({qa}) <= ABS({qb}) * 1.0001 THEN 1 ELSE 0 END), 0) "
        f"FROM data WHERE {qa} IS NOT NULL AND {qb} IS NOT NULL"
    ).fetchone()
    if not n or n < 5:
        return {"n": n or 0, "r": 0.0, "a_le_b_frac": 0.0}
    num = n * sxy - sx * sy
    den_a = max(0.0, n * sxx - sx * sx)
    den_b = max(0.0, n * syy - sy * sy)
    den = math.sqrt(den_a * den_b)
    r = (num / den) if den > 1e-12 else 0.0
    r = max(-1.0, min(1.0, r))
    return {"n": int(n), "r": r, "a_le_b_frac": float(a_le_b) / n}


def _compute_trend_signal(cur: sqlite3.Cursor, col_name: str, agg: str, date_col: str) -> Dict[str, Any]:
    """Measure real trend movement over 100% of periods (first half vs second half + last two periods)."""
    qc = _quote_ident(col_name)
    p_expr = _period_sql_expr(date_col, "month")
    agg_sql = "AVG" if agg == "AVG" else "SUM"
    qd = _quote_ident(date_col)
    rows = cur.execute(
        f"SELECT {p_expr} AS p, {agg_sql}({qc}) AS v FROM data WHERE {qd} IS NOT NULL AND {qc} IS NOT NULL "
        f"GROUP BY p ORDER BY p ASC"
    ).fetchall()
    vals = [float(r[1]) for r in rows if r[1] is not None]
    periods = [str(r[0]) for r in rows if r[1] is not None]
    if len(vals) < 2:
        return {"periods": len(vals), "recent_pct": None, "half_pct": None, "label": None}
    recent_pct = ((vals[-1] - vals[-2]) / abs(vals[-2])) if abs(vals[-2]) > 1e-12 else None
    mid = max(1, len(vals) // 2)
    h1 = sum(vals[:mid]) / mid
    h2 = sum(vals[mid:]) / (len(vals) - mid)
    half_pct = ((h2 - h1) / abs(h1)) if abs(h1) > 1e-12 else None
    return {
        "periods": len(vals),
        "latest_period": periods[-1],
        "prev_period": periods[-2],
        "recent_pct": recent_pct,
        "half_pct": half_pct,
    }


def _rank_dimensions_by_driver_power(
    cur: sqlite3.Cursor,
    dim_cols: List[Dict[str, Any]],
    metric_col: Optional[str],
    metric_agg: str = "SUM",
) -> List[Dict[str, Any]]:
    """Rank categorical columns by how strongly they separate the primary KPI (spread + Pareto concentration)."""
    ranked: List[Dict[str, Any]] = []
    for dc in dim_cols:
        dname = dc["name"]
        qd = _quote_ident(dname)
        if metric_col:
            qm = _quote_ident(metric_col)
            agg_sql = "AVG" if metric_agg == "AVG" else "SUM"
            rows = cur.execute(
                f"SELECT {qd}, {agg_sql}({qm}) AS val, COUNT(*) AS cnt FROM data "
                f"WHERE {qd} IS NOT NULL AND {qm} IS NOT NULL GROUP BY {qd} ORDER BY val DESC"
            ).fetchall()
        else:
            rows = cur.execute(
                f"SELECT {qd}, COUNT(*) AS val, COUNT(*) AS cnt FROM data "
                f"WHERE {qd} IS NOT NULL GROUP BY {qd} ORDER BY val DESC"
            ).fetchall()
        if len(rows) < 2:
            continue
        vals = [float(r[1] or 0) for r in rows]
        total_v = sum(abs(v) for v in vals) or 1.0
        top_lbl = ("TRUE" if rows[0][0] == 1 else "FALSE") if dc["type"] == "boolean" else str(rows[0][0])
        top_share = abs(vals[0]) / total_v
        bot_share = abs(vals[-1]) / total_v
        mean_v = sum(vals) / len(vals)
        std_v = math.sqrt(sum((v - mean_v) ** 2 for v in vals) / len(vals))
        spread_cv = (std_v / abs(mean_v)) if abs(mean_v) > 1e-12 else 0.0
        # Balance informative cardinality (2..15 categories are best for visuals) + real spread
        card_bonus = 1.0 if 2 <= len(rows) <= 12 else (0.75 if len(rows) <= 25 else 0.45)
        driver_score = int(max(10, min(99, round((spread_cv * 55 + top_share * 35 + 20) * card_bonus))))
        ranked.append({
            "column": dname,
            "unique_count": len(rows),
            "top_category": top_lbl,
            "top_share": round(top_share, 4),
            "bottom_share": round(bot_share, 4),
            "spread_cv": round(spread_cv, 3),
            "driver_score": driver_score,
            "reason": f"'{top_lbl}' drives {top_share * 100:.1f}% across {len(rows)} groups"
            + (f" (spread CV {spread_cv:.2f})" if spread_cv >= 0.15 else ""),
        })
    ranked.sort(key=lambda x: x["driver_score"], reverse=True)
    return ranked


def _priority_label(score: int) -> str:
    if score >= 75:
        return "essential"
    if score >= 50:
        return "recommended"
    return "optional"


def suggest_kpis_and_questions(
    columns: List[Dict[str, Any]],
    total_rows: int,
    sqlite_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Automatically LEARN from the actual dataset values and suggest prioritized KPIs + user questions."""
    domain = _detect_domain(columns)
    numeric_cols = [c for c in columns if c["type"] in ("currency", "percentage", "integer", "decimal")]
    date_cols = [c for c in columns if c["type"] in ("date", "datetime")]
    all_dim_cols = [c for c in columns if c["type"] in ("category", "boolean") and not c.get("is_audit_flag")]
    skipped_columns: List[Dict[str, str]] = []

    # Skip constant / single-value columns from KPIs & slicers
    dim_cols = []
    for c in all_dim_cols:
        if c["unique_count"] <= 1:
            skipped_columns.append({"column": c["name"], "reason": "Constant single value (zero variation for slicing)"})
        elif c["unique_count"] <= 60:
            dim_cols.append(c)

    id_cols = [c for c in columns if c["type"] == "identifier"]
    target_cols = [c for c in numeric_cols if TARGET_RE.search(c["name"])]
    measure_cols = [c for c in numeric_cols if not TARGET_RE.search(c["name"])]

    primary_date = date_cols[0]["name"] if date_cols else None
    default_time_comp = "mom" if primary_date else "none"

    learned_insights: List[Dict[str, str]] = []
    discovered_ratios: List[Dict[str, Any]] = []
    num_profiles: Dict[str, Dict[str, Any]] = {}
    trend_signals: Dict[str, Dict[str, Any]] = {}
    driver_rankings: List[Dict[str, Any]] = []
    redundant_pairs: List[Dict[str, Any]] = []

    # --- Deep full-dataset learning pass via SQLite ---
    conn: Optional[sqlite3.Connection] = None
    cur: Optional[sqlite3.Cursor] = None
    if sqlite_path and sqlite_path.exists():
        conn = sqlite3.connect(str(sqlite_path))
        cur = conn.cursor()

    try:
        if cur:
            # 1. Exact numeric statistical profiling across 100% of rows
            for c in numeric_cols:
                prof = _analyze_numeric_column(cur, c["name"], total_rows)
                num_profiles[c["name"]] = prof
                if prof["count"] > 0 and prof["std"] < 1e-12:
                    skipped_columns.append({"column": c["name"], "reason": "Constant numeric value (no variation across rows)"})
                elif prof["neg_count"] > 0 and not LOWER_BETTER_RE.search(c["name"]):
                    learned_insights.append({
                        "kind": "alert",
                        "title": f"Negative values found in '{c['name']}'",
                        "detail": f"{prof['neg_count']:,} row(s) have negative values (min {prof['min']:,.2f}) — could indicate refunds, reversals, or credits worth monitoring.",
                    })

            # Drop constant numeric columns from KPI candidates
            active_measures = [
                c for c in measure_cols
                if c["name"] not in num_profiles or (num_profiles[c["name"]]["count"] > 0 and num_profiles[c["name"]]["std"] >= 1e-12)
            ]
            # Sort active measures by name-signal hint first only to cap pairwise scan at 10
            scan_cols = sorted(
                active_measures,
                key=lambda c: (
                    bool(REVENUE_RE.search(c["name"])),
                    bool(PROFIT_RE.search(c["name"])),
                    bool(COST_RE.search(c["name"])),
                    c["type"] == "currency",
                    num_profiles.get(c["name"], {}).get("cv", 0),
                ),
                reverse=True,
            )[:10]

            # 2. Trend velocity per active measure if date column exists
            if primary_date:
                for c in scan_cols:
                    agg = "AVG" if c["type"] == "percentage" else "SUM"
                    ts = _compute_trend_signal(cur, c["name"], agg, primary_date)
                    trend_signals[c["name"]] = ts

            # 3. Pairwise correlation: GPU (CuPy) / NumPy BLAS vectorized matrix for instant heavy-data analysis!
            pair_metrics = [c for c in scan_cols if c["type"] in ("currency", "integer", "decimal")]
            compute_backend = "sqlite"
            pair_corrs: Dict[Tuple[str, str], Dict[str, Any]] = {}
            if len(pair_metrics) >= 2 and total_rows >= 200:
                cols_buf: Dict[str, List[Optional[float]]] = {}
                sel_expr = ", ".join(_quote_ident(c["name"]) for c in pair_metrics)
                all_rows = cur.execute(f"SELECT {sel_expr} FROM data").fetchall()
                for idx_c, c in enumerate(pair_metrics):
                    cols_buf[c["name"]] = [r[idx_c] for r in all_rows]
                pair_corrs, compute_backend = vectorized_correlation_matrix(cols_buf)
            else:
                for i in range(len(pair_metrics)):
                    for j in range(i + 1, len(pair_metrics)):
                        pair_corrs[(pair_metrics[i]["name"], pair_metrics[j]["name"])] = _compute_pair_correlation(cur, pair_metrics[i]["name"], pair_metrics[j]["name"])

            for i in range(len(pair_metrics)):
                for j in range(i + 1, len(pair_metrics)):
                    ca, cb = pair_metrics[i], pair_metrics[j]
                    pa = num_profiles.get(ca["name"], {})
                    pb = num_profiles.get(cb["name"], {})
                    corr = pair_corrs.get((ca["name"], cb["name"]), {"n": 0, "r": 0.0, "a_le_b_frac": 0.0})
                    r = corr["r"]
                    if abs(r) >= 0.995 and corr["n"] >= 10:
                        redundant_pairs.append({"col_a": ca["name"], "col_b": cb["name"], "r": round(r, 4)})
                        learned_insights.append({
                            "kind": "cleanup",
                            "title": f"Redundant metric pair: '{ca['name']}' ≈ '{cb['name']}'",
                            "detail": f"Correlation r = {r:.3f} across {corr['n']:,} rows — showing both wastes dashboard space.",
                        })
                        continue
                    # Discover meaningful ratio A/B where values are positive & A is usually <= B
                    if (
                        abs(r) >= 0.55
                        and (pa.get("min") or 0) >= 0
                        and (pb.get("min") or 0) > 0
                        and abs(pa.get("mean") or 0) > 0
                        and abs(pb.get("mean") or 0) > 0
                    ):
                        if corr["a_le_b_frac"] >= 0.85 and (pa["mean"] < pb["mean"]):
                            num_c, den_c = ca, cb
                        elif (pb["mean"] < pa["mean"]):
                            # Check reverse containment
                            if abs(pb["mean"]) <= abs(pa["mean"]) * 0.95:
                                num_c, den_c = cb, ca
                            else:
                                continue
                        else:
                            continue
                        # Avoid trivial duplicates of same ratio pair
                        if not any(d["numerator"] == num_c["name"] and d["denominator"] == den_c["name"] for d in discovered_ratios):
                            ratio_val = (num_profiles[num_c["name"]]["sum"] / num_profiles[den_c["name"]]["sum"]) if num_profiles[den_c["name"]]["sum"] else 0.0
                            discovered_ratios.append({
                                "numerator": num_c["name"],
                                "denominator": den_c["name"],
                                "r": round(r, 3),
                                "overall_ratio": round(ratio_val, 4),
                            })
        else:
            active_measures = measure_cols

        # --- Build scored KPI suggestions ---
        suggestions: List[Dict[str, Any]] = []
        redundant_secondaries = {rp["col_b"] for rp in redundant_pairs}

        def add_kpi(**kwargs: Any) -> None:
            score = int(max(15, min(99, kwargs.pop("importance_score", 60))))
            kwargs["importance_score"] = score
            kwargs["priority"] = _priority_label(score)
            kwargs.setdefault("id", f"kpi_{len(suggestions) + 1}_{uuid.uuid4().hex[:6]}")
            kwargs.setdefault("enabled", False)
            kwargs.setdefault("is_custom", False)
            suggestions.append(kwargs)

        for c in active_measures:
            cname = c["name"]
            ctype = c["type"]
            sym = c.get("currency_symbol") or "$"
            is_pct = ctype == "percentage"
            agg = "AVG" if is_pct else "SUM"
            polarity = "lower_better" if LOWER_BETTER_RE.search(cname) else "higher_better"
            t_col = _find_matching_target(cname, target_cols)
            prof = num_profiles.get(cname, {})
            ts = trend_signals.get(cname, {})

            # Data-driven importance scoring (0..100)
            score = 40
            reasons: List[str] = []
            signal_parts: List[str] = []

            # Semantic domain role boost
            if REVENUE_RE.search(cname):
                score += 24
                reasons.append("Core top-line revenue metric")
            elif PROFIT_RE.search(cname):
                score += 22
                reasons.append("Bottom-line profitability metric")
            elif COST_RE.search(cname):
                score += 14
                reasons.append("Key cost/efficiency driver")
            elif QTY_RE.search(cname):
                score += 12
                reasons.append("Operational volume indicator")
            elif ctype == "currency":
                score += 14
                reasons.append("Financial currency metric")
            elif is_pct:
                score += 10
                reasons.append("Rate / percentage metric")

            # Completeness
            comp = prof.get("completeness", 1.0)
            if comp >= 0.95:
                score += 8
            elif comp < 0.7:
                score -= 12
                reasons.append(f"Only {comp * 100:.0f}% populated")

            # Variance / volatility signal (works even for cryptic column names!)
            cv = prof.get("cv", 0.0)
            if cv >= 0.35:
                score += 12
                signal_parts.append(f"High spread (CV {cv:.2f})")
                reasons.append(f"Strong variation across records (CV {cv:.2f})")
            elif cv >= 0.12:
                score += 6
                signal_parts.append(f"CV {cv:.2f}")

            # Real target gap signal
            if t_col and cur:
                t_agg = "AVG" if agg == "AVG" else "SUM"
                act_v = cur.execute(f"SELECT {t_agg}({_quote_ident(cname)}) FROM data").fetchone()[0]
                tgt_v = cur.execute(f"SELECT {t_agg}({_quote_ident(t_col)}) FROM data").fetchone()[0]
                if act_v is not None and tgt_v and abs(tgt_v) > 1e-12:
                    gap_pct = (act_v - tgt_v) / abs(tgt_v)
                    score += 18
                    signal_parts.insert(0, f"{gap_pct * 100:+.1f}% vs {t_col}")
                    reasons.insert(0, f"Has benchmark column '{t_col}' (currently {gap_pct * 100:+.1f}%)")
                    is_miss = (gap_pct < -0.01) if polarity == "higher_better" else (gap_pct > 0.01)
                    if is_miss:
                        score += 8
                        learned_insights.append({
                            "kind": "target",
                            "title": f"Target shortfall detected: '{cname}'",
                            "detail": f"Currently {gap_pct * 100:+.1f}% vs '{t_col}' — automatically prioritized as an essential KPI.",
                        })

            # Real trend velocity signal
            rec_pct = ts.get("recent_pct")
            half_pct = ts.get("half_pct")
            if rec_pct is not None and abs(rec_pct) >= 0.08:
                score += 10
                signal_parts.append(f"Latest {rec_pct * 100:+.1f}%")
                reasons.append(f"Moved {rec_pct * 100:+.1f}% in {ts.get('latest_period')} vs {ts.get('prev_period')}")
                if abs(rec_pct) >= 0.18:
                    learned_insights.append({
                        "kind": "trend",
                        "title": f"Notable momentum in '{cname}'",
                        "detail": f"Changed {rec_pct * 100:+.1f}% from {ts.get('prev_period')} to {ts.get('latest_period')} — worth tracking on a trend chart.",
                    })
            elif half_pct is not None and abs(half_pct) >= 0.10:
                score += 6
                signal_parts.append(f"Trend {half_pct * 100:+.1f}%")

            # Penalize redundant duplicate columns
            if cname in redundant_secondaries:
                score -= 28
                reasons.insert(0, "Near-duplicate of a higher-priority metric")
                signal_parts.insert(0, "Redundant")

            prefix = "Avg " if is_pct else "Total "
            label = cname if cname.lower().startswith(("total ", "avg ", "average ")) else f"{prefix}{cname}"
            fmt_type = "percentage" if is_pct else ("currency" if ctype == "currency" else ("integer" if ctype == "integer" else "number"))
            add_kpi(
                name=label,
                description=f"{agg} of '{cname}'" + (f" vs '{t_col}'" if t_col else ""),
                source_column=cname,
                secondary_column=None,
                aggregation=agg,
                format_type=fmt_type,
                currency_symbol=sym,
                target_value=None,
                target_column=t_col,
                polarity=polarity,
                time_comparison=default_time_comp,
                importance_score=score,
                why_suggested="; ".join(reasons[:2]) if reasons else f"{comp * 100:.0f}% populated numeric metric",
                learned_signal=signal_parts[0] if signal_parts else f"{comp * 100:.0f}% complete",
                dax_hint=f"{'AVERAGE' if agg == 'AVG' else 'SUM'}({_safe_dax_col('Data', cname)})",
            )

        # Add learned ratio KPIs (works for Profit/Revenue AND cryptic correlated columns!)
        rev_col = next((c for c in active_measures if REVENUE_RE.search(c["name"]) and c["type"] in ("currency", "decimal", "integer")), None)
        profit_col = next((c for c in active_measures if PROFIT_RE.search(c["name"]) and c["type"] in ("currency", "decimal", "integer")), None)
        cost_col = next((c for c in active_measures if COST_RE.search(c["name"]) and c["type"] in ("currency", "decimal", "integer")), None)
        added_ratio_pairs = set()

        def _maybe_add_ratio(num_name: str, den_name: str, label: str, pol: str, sc: int, reason: str, signal: str, sym: str = "$") -> None:
            key = (num_name, den_name)
            if key in added_ratio_pairs:
                return
            added_ratio_pairs.add(key)
            add_kpi(
                name=label,
                description=f"Derived ratio: Total {num_name} ÷ Total {den_name}",
                source_column=num_name,
                secondary_column=den_name,
                aggregation="RATIO",
                format_type="percentage",
                currency_symbol=sym,
                target_value=None,
                target_column=None,
                polarity=pol,
                time_comparison=default_time_comp,
                importance_score=sc,
                why_suggested=reason,
                learned_signal=signal,
                dax_hint=f"DIVIDE(SUM({_safe_dax_col('Data', num_name)}), SUM({_safe_dax_col('Data', den_name)}), 0)",
            )

        if rev_col and profit_col:
            _maybe_add_ratio(
                profit_col["name"], rev_col["name"], "Profit Margin %", "higher_better", 90,
                "Essential efficiency ratio linking profit directly to revenue",
                "Key derived ratio", rev_col.get("currency_symbol") or "$",
            )
        elif rev_col and cost_col:
            _maybe_add_ratio(
                cost_col["name"], rev_col["name"], "Cost-to-Revenue %", "lower_better", 80,
                "Tracks cost efficiency as a share of total revenue",
                "Key efficiency ratio", rev_col.get("currency_symbol") or "$",
            )

        # Add top data-discovered ratio candidates from correlation scan (skip redundant columns & mismatched units!)
        col_types_map = {c["name"]: c["type"] for c in columns}
        for dr in discovered_ratios:
            n_col, d_col = dr["numerator"], dr["denominator"]
            if n_col in redundant_secondaries or d_col in redundant_secondaries:
                continue
            if (n_col, d_col) in added_ratio_pairs:
                continue
            if not (0.02 <= dr["overall_ratio"] <= 0.98):
                continue
            nt, dt_ = col_types_map.get(n_col), col_types_map.get(d_col)
            if (nt == "currency") != (dt_ == "currency"):
                # Don't turn e.g. Units / Dollars into a weird percentage
                continue
            if len(added_ratio_pairs) >= 3:
                break
            pol = "lower_better" if LOWER_BETTER_RE.search(n_col) else "higher_better"
            _maybe_add_ratio(
                n_col, d_col, f"{n_col} / {d_col} %", pol, 74,
                f"Auto-discovered from data: r={dr['r']:.2f} correlation, currently {dr['overall_ratio'] * 100:.1f}%",
                f"Discovered (r={dr['r']:.2f})",
            )
            learned_insights.append({
                "kind": "ratio",
                "title": f"Auto-discovered ratio: {n_col} ÷ {d_col}",
                "detail": f"These columns move together (r = {dr['r']:.2f}) with an overall ratio of {dr['overall_ratio'] * 100:.1f}% — great candidate for a KPI ratio.",
            })

        # Distinct Entity / Intensity KPI (e.g. Unique Orders + Revenue per Order)
        if id_cols:
            primary_id = id_cols[0]
            add_kpi(
                name=f"Unique {primary_id['name']}",
                description=f"Distinct count of '{primary_id['name']}' (never summed!)",
                source_column=primary_id["name"],
                secondary_column=None,
                aggregation="DISTINCTCOUNT",
                format_type="integer",
                currency_symbol="$",
                target_value=None,
                target_column=None,
                polarity="higher_better",
                time_comparison=default_time_comp,
                importance_score=66,
                why_suggested="Counts unique entities accurately instead of summing IDs",
                learned_signal=f"{primary_id['unique_count']:,} unique",
                dax_hint=f"DISTINCTCOUNT({_safe_dax_col('Data', primary_id['name'])})",
            )
        else:
            add_kpi(
                name="Total Records",
                description=f"Exact row count across all {total_rows:,} cleaned records",
                source_column=columns[0]["name"] if columns else None,
                secondary_column=None,
                aggregation="COUNT",
                format_type="integer",
                currency_symbol="$",
                target_value=None,
                target_column=None,
                polarity="higher_better",
                time_comparison=default_time_comp,
                importance_score=52,
                why_suggested="Baseline volume metric across all cleaned rows",
                learned_signal=f"{total_rows:,} rows",
                dax_hint="COUNTROWS('Data')",
            )

        # Sort KPIs by learned importance score descending and auto-enable top 5!
        suggestions.sort(key=lambda k: k["importance_score"], reverse=True)
        for idx, k in enumerate(suggestions):
            k["enabled"] = idx < 5 and k["learned_signal"] != "Redundant"

        # 4. Rank dimensions by real explanatory power against the #1 learned KPI!
        top_kpi = next((k for k in suggestions if k["source_column"] and k["aggregation"] in ("SUM", "AVG")), None)
        if cur and dim_cols:
            driver_rankings = _rank_dimensions_by_driver_power(
                cur,
                dim_cols,
                top_kpi["source_column"] if top_kpi else None,
                top_kpi["aggregation"] if top_kpi else "SUM",
            )
            if driver_rankings:
                best_d = driver_rankings[0]
                metric_lbl = top_kpi["name"] if top_kpi else "record count"
                learned_insights.insert(0, {
                    "kind": "driver",
                    "title": f"Top driver dimension: '{best_d['column']}'",
                    "detail": f"Explains the biggest spread in {metric_lbl} — '{best_d['top_category']}' alone accounts for {best_d['top_share'] * 100:.1f}% across {best_d['unique_count']} categories.",
                })
    finally:
        if conn:
            conn.close()

    # Keep insights focused & deduplicated (top 6 most valuable)
    learned_insights = learned_insights[:6]

    ranked_dim_names = [d["column"] for d in driver_rankings] if driver_rankings else [c["name"] for c in dim_cols]

    goal_options = [
        {"id": "executive", "label": "Executive Performance Overview", "desc": "Headline KPIs, trends, and top breakdowns at a glance"},
        {"id": "target_tracking", "label": "Target vs. Actual Tracking", "desc": "Highlight variance, attainment %, and green/red status"},
        {"id": "growth_trend", "label": "Growth & Trend Monitoring", "desc": "Track MoM / YoY changes and seasonality over time"},
        {"id": "segment_comparison", "label": "Segment / Category Comparison", "desc": "Rank top and bottom performers across categories"},
        {"id": "efficiency_risk", "label": "Efficiency, Cost & Risk Alerts", "desc": "Focus on ratios, margins, anomalies, and lower-is-better KPIs"},
    ]

    questions = [
        {
            "id": "q_goal",
            "title": "What should this KPI dashboard help you decide or monitor?",
            "subtitle": f"Detected domain: {domain} ({total_rows:,} cleaned rows, {len(columns)} columns)",
            "type": "single",
            "options": goal_options,
        },
        {
            "id": "q_kpis",
            "title": "Which KPIs should be shown on your dashboard?",
            "subtitle": "Auto-ranked by what I learned from your data (target gaps, volatility, trends & correlations). Toggle or customize freely.",
            "type": "kpis",
        },
        {
            "id": "q_benchmark",
            "title": "How should each KPI be benchmarked?",
            "subtitle": (
                f"Detected target column(s): {', '.join(t['name'] for t in target_cols)}."
                if target_cols
                else "No target/budget column found — you can enter numeric targets per KPI or use period-over-period comparisons."
            ),
            "type": "benchmark",
            "has_date": bool(date_cols),
            "has_target_cols": bool(target_cols),
        },
        {
            "id": "q_slice",
            "title": "How would you like to slice, filter & trend your KPIs?",
            "subtitle": "Dimensions are auto-ranked by explanatory power over your #1 KPI.",
            "type": "slice",
        },
    ]

    enabled_kpis_list = [k for k in suggestions if k["enabled"]]
    essential_cnt = sum(1 for k in enabled_kpis_list if k["priority"] == "essential")
    ratio_names = [k["name"] for k in enabled_kpis_list if k["aggregation"] == "RATIO"]
    generation_summary = (
        f"I analyzed all {total_rows:,} cleaned rows and generated {len(suggestions)} KPI candidates "
        f"(auto-selecting the top {len(enabled_kpis_list)}"
        + (f", including {essential_cnt} essential" if essential_cnt else "")
        + ")."
    )
    if enabled_kpis_list:
        generation_summary += f" Top picks: {', '.join(k['name'] for k in enabled_kpis_list[:4])}."
    if ratio_names:
        generation_summary += f" Discovered ratio KPI(s): {', '.join(ratio_names)}."
    if driver_rankings:
        generation_summary += f" Best breakdown driver is '{driver_rankings[0]['column']}' ({driver_rankings[0]['top_category']} = {driver_rankings[0]['top_share'] * 100:.1f}%)."
    if skipped_columns:
        generation_summary += f" Skipped {len(skipped_columns)} non-informative constant column(s)."

    return {
        "domain": domain,
        "generation_summary": generation_summary,
        "date_columns": [c["name"] for c in date_cols],
        "dimension_columns": ranked_dim_names,
        "numeric_columns": [c["name"] for c in numeric_cols],
        "target_columns": [c["name"] for c in target_cols],
        "id_columns": [c["name"] for c in id_cols],
        "default_date_column": primary_date,
        "default_breakdowns": ranked_dim_names[:3],
        "default_slicers": ranked_dim_names[:3],
        "suggested_kpis": suggestions,
        "learned_insights": learned_insights,
        "driver_rankings": driver_rankings,
        "discovered_ratios": discovered_ratios,
        "skipped_columns": skipped_columns,
        "compute_backend": locals().get("compute_backend", "cpu_numpy"),
        "hardware": detect_hardware(),
        "questions": questions,
        "themes": list(THEMES.values()),
    }


def parse_user_intent(prompt: str, columns: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Lightweight deterministic NL parser mapping a user's plain-English KPI request to their columns."""
    text = (prompt or "").strip()
    low = text.lower()
    if not text:
        return {"matched_kpis": [], "notes": ["Enter a description of what you want your KPIs to show."]}

    notes: List[str] = []
    # Time grain
    time_grain = "month"
    if any(w in low for w in ("daily", "by day", "per day")):
        time_grain = "day"
    elif any(w in low for w in ("weekly", "by week", "per week")):
        time_grain = "week"
    elif any(w in low for w in ("quarterly", "by quarter", "qoq")):
        time_grain = "quarter"
    elif any(w in low for w in ("yearly", "annual", "by year", "yoy")):
        time_grain = "year"

    # Comparison mode
    time_comp = "none"
    if "yoy" in low or "year over year" in low or "year-over-year" in low or "last year" in low:
        time_comp = "yoy"
    elif "mom" in low or "month over month" in low or "month-over-month" in low or "last month" in low:
        time_comp = "mom"
    elif "qoq" in low or "quarter over quarter" in low:
        time_comp = "qoq"
    elif "vs prior" in low or "previous period" in low or "trend" in low:
        time_comp = "prior_period"

    # Top N
    top_n = None
    m_top = re.search(r"\btop\s+(\d{1,2})\b", low)
    if m_top:
        top_n = max(3, min(25, int(m_top.group(1))))
        notes.append(f"Set breakdown ranking to Top {top_n}.")

    # Match referenced columns by token overlap
    matched_numeric: List[Dict[str, Any]] = []
    matched_dims: List[Dict[str, Any]] = []
    matched_dates: List[Dict[str, Any]] = []
    target_cols = [c for c in columns if TARGET_RE.search(c["name"]) and c["type"] in ("currency", "integer", "decimal", "percentage")]

    for col in columns:
        cname_low = col["name"].lower()
        tokens = [t for t in re.split(r"[^a-z0-9]+", cname_low) if len(t) >= 3]
        hit = cname_low in low or any(re.search(rf"\b{re.escape(t)}s?\b", low) for t in tokens)
        if not hit:
            continue
        if col["type"] in ("date", "datetime"):
            matched_dates.append(col)
        elif col["type"] in ("category", "boolean"):
            matched_dims.append(col)
        elif col["type"] in ("currency", "percentage", "integer", "decimal", "identifier"):
            matched_numeric.append(col)

    matched_kpis: List[Dict[str, Any]] = []
    for col in matched_numeric:
        if TARGET_RE.search(col["name"]) and "vs target" in low:
            continue
        ctype = col["type"]
        if ctype == "identifier":
            agg = "DISTINCTCOUNT"
            fmt = "integer"
            label = f"Unique {col['name']}"
        elif ctype == "percentage" or "average" in low or "avg " in low:
            agg = "AVG"
            fmt = "percentage" if ctype == "percentage" else ("currency" if ctype == "currency" else "number")
            label = f"Avg {col['name']}"
        else:
            agg = "SUM"
            fmt = "currency" if ctype == "currency" else ("integer" if ctype == "integer" else "number")
            label = f"Total {col['name']}"
        t_col = _find_matching_target(col["name"], target_cols) if ("target" in low or "budget" in low or "vs" in low) else None
        matched_kpis.append({
            "id": f"kpi_nl_{uuid.uuid4().hex[:6]}",
            "name": label,
            "description": f"Matched from your request: \"{text[:80]}\"",
            "source_column": col["name"],
            "secondary_column": None,
            "aggregation": agg,
            "format_type": fmt,
            "currency_symbol": col.get("currency_symbol") or "$",
            "target_value": None,
            "target_column": t_col,
            "polarity": "lower_better" if LOWER_BETTER_RE.search(col["name"]) else "higher_better",
            "time_comparison": time_comp,
            "enabled": True,
            "is_custom": False,
        })

    # Detect explicit ratio intent like "margin" or "conversion"
    if "margin" in low and not any("margin" in k["name"].lower() for k in matched_kpis):
        p_col = next((c for c in columns if PROFIT_RE.search(c["name"]) and c["type"] in ("currency", "decimal", "integer")), None)
        r_col = next((c for c in columns if REVENUE_RE.search(c["name"]) and c["type"] in ("currency", "decimal", "integer")), None)
        if p_col and r_col:
            matched_kpis.append({
                "id": f"kpi_nl_{uuid.uuid4().hex[:6]}",
                "name": "Profit Margin %",
                "description": f"Derived from your request: {p_col['name']} ÷ {r_col['name']}",
                "source_column": p_col["name"],
                "secondary_column": r_col["name"],
                "aggregation": "RATIO",
                "format_type": "percentage",
                "currency_symbol": r_col.get("currency_symbol") or "$",
                "target_value": None,
                "target_column": None,
                "polarity": "higher_better",
                "time_comparison": time_comp,
                "enabled": True,
                "is_custom": True,
            })

    if matched_kpis:
        notes.append(f"Matched {len(matched_kpis)} KPI(s): {', '.join(k['name'] for k in matched_kpis)}.")
    else:
        notes.append("No specific numeric column matched your wording directly; try naming exact columns from the list.")
    if matched_dims:
        notes.append(f"Breakdown dimension(s): {', '.join(d['name'] for d in matched_dims)}.")
    if time_comp != "none":
        notes.append(f"Enabled time comparison: {time_comp.upper()}.")

    return {
        "matched_kpis": matched_kpis,
        "breakdown_columns": [d["name"] for d in matched_dims],
        "primary_date_column": matched_dates[0]["name"] if matched_dates else None,
        "time_grain": time_grain,
        "time_comparison": time_comp,
        "top_n": top_n,
        "notes": notes,
    }


def _fmt_insight_val(val: Optional[float], fmt_type: str = "number", sym: str = "$") -> str:
    if val is None:
        return "—"
    v = float(val)
    av = abs(v)
    sign = "-" if v < 0 else ""
    if fmt_type == "percentage":
        return f"{v * 100:.1f}%"
    if fmt_type == "integer":
        return f"{int(round(v)):,}"
    if fmt_type == "currency":
        if av >= 1e9:
            return f"{sign}{sym}{av / 1e9:.2f}B"
        if av >= 1e6:
            return f"{sign}{sym}{av / 1e6:.2f}M"
        if av >= 1e4:
            return f"{sign}{sym}{int(round(av)):,}"
        return f"{sign}{sym}{av:,.2f}"
    if av >= 1e6:
        return f"{v / 1e6:.2f}M"
    return f"{v:,.2f}"


def _generate_executive_insights(
    kpi_results: List[Dict[str, Any]],
    primary_kpi: Dict[str, Any],
    trend_series: List[Dict[str, Any]],
    breakdowns: List[Dict[str, Any]],
    filtered_rows: int,
    total_rows: int,
    active_filters: Dict[str, str],
) -> Dict[str, Any]:
    """Generate dynamic, data-backed executive insights right after KPI indicators update."""
    cards: List[Dict[str, str]] = []
    actions: List[str] = []

    p_name = primary_kpi.get("name", "Primary KPI")
    p_fmt = primary_kpi.get("format_type", "number")
    p_sym = primary_kpi.get("currency_symbol", "$")

    # 1. Headline summary
    on_track = sum(1 for k in kpi_results if k["status"] == "good")
    off_track = sum(1 for k in kpi_results if k["status"] == "bad")
    watch = sum(1 for k in kpi_results if k["status"] == "warn")
    scope_txt = (
        f"For {', '.join(f'{c}={v}' for c, v in active_filters.items() if v and v != '__ALL__')} ({filtered_rows:,} of {total_rows:,} rows)"
        if filtered_rows < total_rows
        else f"Across all {total_rows:,} cleaned records"
    )
    pk_res = next((k for k in kpi_results if k["name"] == p_name), kpi_results[0] if kpi_results else None)
    summary = f"{scope_txt}: "
    if pk_res and pk_res["value"] is not None:
        summary += f"{pk_res['name']} is {_fmt_insight_val(pk_res['value'], pk_res['format_type'], pk_res['currency_symbol'])}"
        if pk_res.get("variance_pct") is not None:
            dir_word = "above" if pk_res["variance_pct"] >= 0 else "below"
            summary += f" ({abs(pk_res['variance_pct'] * 100):.1f}% {dir_word} target)"
        elif pk_res.get("period_delta_pct") is not None:
            dir_word = "up" if pk_res["period_delta_pct"] >= 0 else "down"
            summary += f" ({dir_word} {abs(pk_res['period_delta_pct'] * 100):.1f}% vs prior period)"
        summary += "."
    if on_track + off_track + watch > 0:
        summary += f" Status mix: {on_track} on track, {watch} watch, {off_track} off track."

    # 2. Target wins & shortfalls
    with_target = [k for k in kpi_results if k.get("variance_pct") is not None]
    bad_kpis = sorted([k for k in with_target if k["status"] == "bad"], key=lambda x: abs(x["variance_pct"]), reverse=True)
    good_kpis = sorted([k for k in with_target if k["status"] == "good"], key=lambda x: abs(x["variance_pct"]), reverse=True)
    if bad_kpis:
        b = bad_kpis[0]
        cards.append({
            "kind": "bad",
            "title": f"Needs Attention: {b['name']}",
            "detail": (
                f"Actual {_fmt_insight_val(b['value'], b['format_type'], b['currency_symbol'])} vs target "
                f"{_fmt_insight_val(b['target_value'], b['format_type'], b['currency_symbol'])} "
                f"({b['variance_pct'] * 100:+.1f}% variance)."
            ),
        })
        actions.append(f"Prioritize diagnosing why '{b['name']}' missed its target by {abs(b['variance_pct'] * 100):.1f}%.")
    if good_kpis:
        g = good_kpis[0]
        cards.append({
            "kind": "good",
            "title": f"Strong Beat: {g['name']}",
            "detail": (
                f"Actual {_fmt_insight_val(g['value'], g['format_type'], g['currency_symbol'])} beat target "
                f"{_fmt_insight_val(g['target_value'], g['format_type'], g['currency_symbol'])} "
                f"({g['variance_pct'] * 100:+.1f}%)."
            ),
        })

    # 3. Period trend insights
    valid_trend = [t for t in trend_series if t.get("value") is not None]
    if len(valid_trend) >= 2:
        peak = max(valid_trend, key=lambda x: float(x["value"]))
        trough = min(valid_trend, key=lambda x: float(x["value"]))
        last, prev = valid_trend[-1], valid_trend[-2]
        chg = ((float(last["value"]) - float(prev["value"])) / abs(float(prev["value"]))) if abs(float(prev["value"])) > 1e-12 else None
        if chg is not None:
            trend_kind = "good" if chg >= 0 else "warn"
            arrow = "rose" if chg >= 0 else "fell"
            cards.append({
                "kind": trend_kind,
                "title": f"Latest Period: {arrow.title()} {abs(chg * 100):.1f}%",
                "detail": (
                    f"{p_name} moved from {_fmt_insight_val(prev['value'], p_fmt, p_sym)} ({prev['period']}) "
                    f"to {_fmt_insight_val(last['value'], p_fmt, p_sym)} ({last['period']})."
                ),
            })
            if abs(chg) >= 0.15:
                actions.append(f"Review drivers behind the {chg * 100:+.1f}% shift between {prev['period']} and {last['period']}.")
        cards.append({
            "kind": "info",
            "title": f"Peak vs Low Period",
            "detail": (
                f"Highest: {peak['period']} ({_fmt_insight_val(peak['value'], p_fmt, p_sym)}) • "
                f"Lowest: {trough['period']} ({_fmt_insight_val(trough['value'], p_fmt, p_sym)})."
            ),
        })

    # 4. Top / Bottom driver & concentration insights
    if breakdowns and breakdowns[0].get("items"):
        bd = breakdowns[0]
        items = bd["items"]
        top_it = items[0]
        bot_it = items[-1]
        cards.append({
            "kind": "driver",
            "title": f"Top {bd['column']}: {top_it['label']}",
            "detail": (
                f"Contributes {top_it['share'] * 100:.1f}% of {bd['kpi_name']} "
                f"({_fmt_insight_val(top_it['value'], p_fmt, p_sym)})."
            ),
        })
        if len(items) >= 2 and float(bot_it["value"]) > 0 and float(top_it["value"]) > 0:
            mult = float(top_it["value"]) / float(bot_it["value"])
            if mult >= 1.25:
                cards.append({
                    "kind": "info",
                    "title": f"Performance Gap: {mult:.1f}× spread",
                    "detail": (
                        f"'{top_it['label']}' leads '{bot_it['label']}' "
                        f"({_fmt_insight_val(bot_it['value'], p_fmt, p_sym)}, {bot_it['share'] * 100:.1f}% share)."
                    ),
                })
                actions.append(f"Compare '{top_it['label']}' playbook against '{bot_it['label']}' to lift underperforming segments.")
        if len(items) >= 3:
            top2_share = sum(float(x["share"]) for x in items[:2])
            if top2_share >= 0.60:
                cards.append({
                    "kind": "warn",
                    "title": f"High Concentration ({top2_share * 100:.1f}%)",
                    "detail": f"Top 2 {bd['column']} values ('{items[0]['label']}', '{items[1]['label']}') drive over 60% of {bd['kpi_name']}.",
                })
                actions.append(f"Diversify dependency beyond top 2 {bd['column']} segments to reduce concentration risk.")

    # Secondary period movers across non-primary KPIs
    movers = sorted(
        [k for k in kpi_results if k.get("period_delta_pct") is not None and k["name"] != p_name and abs(k["period_delta_pct"]) >= 0.15],
        key=lambda x: abs(x["period_delta_pct"]),
        reverse=True,
    )
    if movers:
        mv = movers[0]
        is_pos_move = (mv["period_delta_pct"] >= 0) if mv["polarity"] == "higher_better" else (mv["period_delta_pct"] <= 0)
        cards.append({
            "kind": "good" if is_pos_move else "warn",
            "title": f"Biggest Mover: {mv['name']}",
            "detail": f"Shifted {mv['period_delta_pct'] * 100:+.1f}% ({mv.get('period_label') or 'vs prior period'}).",
        })

    if not actions:
        actions.append("Track these KPIs weekly and set explicit numeric targets in Step 3 for automated Red/Amber/Green alerts.")

    return {
        "summary": summary,
        "cards": cards[:6],
        "actions": actions[:3],
    }


def _sql_agg_expr(kpi: KPIItem) -> str:
    col = _quote_ident(kpi.source_column) if kpi.source_column else "*"
    agg = kpi.aggregation
    if agg == "SUM":
        return f"COALESCE(SUM({col}), 0)"
    if agg == "AVG":
        return f"AVG({col})"
    if agg == "COUNT":
        return f"COUNT({col})" if kpi.source_column else "COUNT(*)"
    if agg == "DISTINCTCOUNT":
        return f"COUNT(DISTINCT {col})"
    if agg == "MIN":
        return f"MIN({col})"
    if agg == "MAX":
        return f"MAX({col})"
    if agg == "RATIO" and kpi.source_column and kpi.secondary_column:
        s1 = _quote_ident(kpi.source_column)
        s2 = _quote_ident(kpi.secondary_column)
        return f"CASE WHEN COALESCE(SUM({s2}), 0) = 0 THEN NULL ELSE CAST(SUM({s1}) AS REAL) / SUM({s2}) END"
    return "COUNT(*)"


def _period_sql_expr(date_col: str, grain: str) -> str:
    qd = _quote_ident(date_col)
    if grain == "year":
        return f"SUBSTR({qd}, 1, 4)"
    if grain == "quarter":
        return (
            f"SUBSTR({qd}, 1, 4) || '-Q' || "
            f"CAST(((CAST(SUBSTR({qd}, 6, 2) AS INTEGER) - 1) / 3) + 1 AS TEXT)"
        )
    if grain == "week":
        return f"STRFTIME('%Y-W%W', {qd})"
    if grain == "day":
        return f"SUBSTR({qd}, 1, 10)"
    return f"SUBSTR({qd}, 1, 7)"  # month default


def compute_dashboard_preview(
    sqlite_path: Path,
    columns: List[Dict[str, Any]],
    cfg: KPIConfigRequest,
    filters: Optional[Dict[str, str]] = None,
    sort_col: Optional[str] = None,
    sort_dir: str = "desc",
    table_offset: int = 0,
    table_limit: int = 25,
) -> Dict[str, Any]:
    """Compute 100% exact dashboard preview over ALL cleaned rows using SQLite."""
    conn = sqlite3.connect(str(sqlite_path))
    cur = conn.cursor()
    col_names = {c["name"] for c in columns}
    col_map = {c["name"]: c for c in columns}

    # Build WHERE clause for active slicers
    where_parts: List[str] = []
    params: List[Any] = []
    active_filters = filters or {}
    for fcol, fval in active_filters.items():
        if fcol in col_names and fval not in (None, "", "__ALL__"):
            if col_map[fcol]["type"] == "boolean":
                where_parts.append(f"{_quote_ident(fcol)} = ?")
                params.append(1 if str(fval).lower() in ("true", "1", "yes") else 0)
            else:
                where_parts.append(f"{_quote_ident(fcol)} = ?")
                params.append(fval)

    where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
    filtered_rows = cur.execute(f"SELECT COUNT(*) FROM data{where_sql}", params).fetchone()[0]
    total_rows = cur.execute("SELECT COUNT(*) FROM data").fetchone()[0]

    # Slicer option values (top 40 distinct values per slicer column)
    slicer_options: Dict[str, List[Dict[str, Any]]] = {}
    for scol in cfg.slicer_columns[:4]:
        if scol not in col_names:
            continue
        qsc = _quote_ident(scol)
        rows = cur.execute(
            f"SELECT {qsc}, COUNT(*) AS cnt FROM data WHERE {qsc} IS NOT NULL GROUP BY {qsc} ORDER BY cnt DESC LIMIT 40"
        ).fetchall()
        slicer_options[scol] = [
            {
                "value": ("TRUE" if r[0] == 1 else "FALSE") if col_map[scol]["type"] == "boolean" else str(r[0]),
                "count": r[1],
            }
            for r in rows
        ]

    enabled_kpis = [k for k in cfg.kpis if k.enabled and (k.source_column in col_names or k.aggregation == "COUNT")]
    if not enabled_kpis and columns:
        enabled_kpis = [
            KPIItem(
                id="fallback_cnt",
                name="Total Records",
                source_column=columns[0]["name"],
                aggregation="COUNT",
                format_type="integer",
            )
        ]

    # Determine date column & latest two periods for period-over-period delta
    date_col = cfg.primary_date_column if (cfg.primary_date_column and cfg.primary_date_column in col_names) else None
    latest_period = None
    prev_period = None
    p_expr = None
    if date_col:
        p_expr = _period_sql_expr(date_col, cfg.time_grain)
        d_where = (where_sql + f" AND {_quote_ident(date_col)} IS NOT NULL") if where_sql else f" WHERE {_quote_ident(date_col)} IS NOT NULL"
        periods = [
            r[0] for r in cur.execute(
                f"SELECT DISTINCT {p_expr} AS p FROM data{d_where} ORDER BY p DESC LIMIT 2", params
            ).fetchall() if r[0]
        ]
        if len(periods) == 2:
            latest_period, prev_period = periods[0], periods[1]

    # KPI Cards
    kpi_results: List[Dict[str, Any]] = []
    for k in enabled_kpis:
        expr = _sql_agg_expr(k)
        val = cur.execute(f"SELECT {expr} FROM data{where_sql}", params).fetchone()[0]
        target_val: Optional[float] = k.target_value
        if target_val is None and k.target_column and k.target_column in col_names:
            t_agg = "AVG" if k.aggregation == "AVG" else "SUM"
            target_val = cur.execute(
                f"SELECT {t_agg}({_quote_ident(k.target_column)}) FROM data{where_sql}", params
            ).fetchone()[0]

        variance = None
        variance_pct = None
        status = "neutral"
        if val is not None and target_val is not None and target_val != 0:
            variance = val - target_val
            variance_pct = variance / abs(target_val)
            if k.polarity == "higher_better":
                status = "good" if val >= target_val else ("warn" if val >= target_val * 0.9 else "bad")
            else:
                status = "good" if val <= target_val else ("warn" if val <= target_val * 1.1 else "bad")

        period_delta_pct = None
        period_label = None
        if k.time_comparison != "none" and date_col and p_expr and latest_period and prev_period:
            d_base = f" AND " if where_sql else " WHERE "
            cur_v = cur.execute(
                f"SELECT {expr} FROM data{where_sql}{d_base}{p_expr} = ?", params + [latest_period]
            ).fetchone()[0]
            prv_v = cur.execute(
                f"SELECT {expr} FROM data{where_sql}{d_base}{p_expr} = ?", params + [prev_period]
            ).fetchone()[0]
            if cur_v is not None and prv_v is not None and prv_v != 0:
                period_delta_pct = (cur_v - prv_v) / abs(prv_v)
                period_label = f"{latest_period} vs {prev_period}"
                if status == "neutral":
                    if k.polarity == "higher_better":
                        status = "good" if period_delta_pct >= 0 else "bad"
                    else:
                        status = "good" if period_delta_pct <= 0 else "bad"

        kpi_results.append({
            "id": k.id,
            "name": k.name,
            "description": k.description,
            "value": val,
            "format_type": k.format_type,
            "currency_symbol": k.currency_symbol,
            "aggregation": k.aggregation,
            "target_value": target_val,
            "target_source": k.target_column or ("manual" if k.target_value is not None else None),
            "variance": variance,
            "variance_pct": variance_pct,
            "period_delta_pct": period_delta_pct,
            "period_label": period_label,
            "polarity": k.polarity,
            "status": status,
        })

    # Primary KPI for charts
    primary_kpi = enabled_kpis[0]
    p_agg_sql = _sql_agg_expr(primary_kpi)
    primary_target_sql = (
        f"SUM({_quote_ident(primary_kpi.target_column)})"
        if (primary_kpi.target_column and primary_kpi.target_column in col_names and primary_kpi.aggregation != "AVG")
        else (f"AVG({_quote_ident(primary_kpi.target_column)})" if (primary_kpi.target_column and primary_kpi.target_column in col_names) else None)
    )

    # Time Trend chart
    trend_series: List[Dict[str, Any]] = []
    if date_col and p_expr:
        d_clause = (where_sql + f" AND {_quote_ident(date_col)} IS NOT NULL") if where_sql else f" WHERE {_quote_ident(date_col)} IS NOT NULL"
        sel_target = f", {primary_target_sql}" if primary_target_sql else ", NULL"
        rows = cur.execute(
            f"SELECT {p_expr} AS period, {p_agg_sql} AS val{sel_target} FROM data{d_clause} GROUP BY period ORDER BY period ASC",
            params,
        ).fetchall()
        for r in rows:
            if r[0]:
                trend_series.append({"period": str(r[0]), "value": r[1] if r[1] is not None else 0, "target": r[2]})

    # Category Breakdown bar chart (Primary breakdown)
    breakdowns: List[Dict[str, Any]] = []
    for bcol in [b for b in cfg.breakdown_columns if b in col_names][:2]:
        qb = _quote_ident(bcol)
        b_clause = (where_sql + f" AND {qb} IS NOT NULL") if where_sql else f" WHERE {qb} IS NOT NULL"
        sel_target = f", {primary_target_sql}" if primary_target_sql else ", NULL"
        rows = cur.execute(
            f"SELECT {qb} AS label, {p_agg_sql} AS val{sel_target} FROM data{b_clause} GROUP BY label ORDER BY val DESC LIMIT ?",
            params + [max(3, min(20, cfg.top_n))],
        ).fetchall()
        total_b = sum(float(r[1] or 0) for r in rows)
        items = []
        for r in rows:
            lbl = ("TRUE" if r[0] == 1 else "FALSE") if col_map[bcol]["type"] == "boolean" else str(r[0])
            val = float(r[1] or 0)
            items.append({
                "label": lbl,
                "value": val,
                "target": r[2],
                "share": (val / total_b) if total_b > 0 else 0,
            })
        breakdowns.append({"column": bcol, "kpi_name": primary_kpi.name, "format_type": primary_kpi.format_type, "currency_symbol": primary_kpi.currency_symbol, "items": items})

    # Detail table preview (paginated over 100% of filtered rows)
    display_cols = [c["name"] for c in columns[:10]]
    qdisp = ", ".join(_quote_ident(n) for n in display_cols)
    order_sql = ""
    if sort_col and sort_col in col_names:
        dir_kw = "ASC" if sort_dir.lower() == "asc" else "DESC"
        order_sql = f" ORDER BY {_quote_ident(sort_col)} {dir_kw}"
    table_rows_raw = cur.execute(
        f"SELECT {qdisp} FROM data{where_sql}{order_sql} LIMIT ? OFFSET ?",
        params + [table_limit, table_offset],
    ).fetchall()
    table_rows = []
    for r in table_rows_raw:
        rec = {}
        for cname, v in zip(display_cols, r):
            rec[cname] = (bool(v) if (v is not None and col_map[cname]["type"] == "boolean") else v)
        table_rows.append(rec)

    conn.close()

    primary_kpi_meta = {"name": primary_kpi.name, "format_type": primary_kpi.format_type, "currency_symbol": primary_kpi.currency_symbol}
    exec_insights = _generate_executive_insights(
        kpi_results=kpi_results,
        primary_kpi=primary_kpi_meta,
        trend_series=trend_series,
        breakdowns=breakdowns,
        filtered_rows=filtered_rows,
        total_rows=total_rows,
        active_filters=active_filters,
    )

    return {
        "theme": THEMES.get(cfg.theme_id, THEMES["executive_amber"]),
        "project_name": cfg.project_name,
        "goal": cfg.goal,
        "total_rows": total_rows,
        "filtered_rows": filtered_rows,
        "active_filters": active_filters,
        "slicer_options": slicer_options,
        "kpis": kpi_results,
        "insights": exec_insights,
        "primary_kpi": primary_kpi_meta,
        "date_column": date_col,
        "time_grain": cfg.time_grain,
        "trend_series": trend_series,
        "breakdowns": breakdowns,
        "table": {
            "columns": [{"name": n, "type": col_map[n]["type"], "currency_symbol": col_map[n].get("currency_symbol", "$")} for n in display_cols],
            "rows": table_rows,
            "total": filtered_rows,
            "offset": table_offset,
            "limit": table_limit,
        },
        "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
