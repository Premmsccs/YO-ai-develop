"""
chat.py  —  FastAPI router

FIXES:
  - BUG 1  : response payload includes both insight string AND bullets list
  - BUG 2  : premature SQL truncation removed from single_call()
  - BUG 3  : execute_with_retry() applies transforms once upfront, re-applies on repair
  - BUG 4/5: _best_label_key() handles all-numeric result sets correctly
  - BUG 6  : chart_y_key verified against actual result columns before use
  - BUG 7  : pending_requests shield path re-raises cleanly
  - BUG 8  : trend direction computed on time-sorted data
"""

import re
import json
import asyncio
import threading
import time as _time
from typing import Any
from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.db.session import execute_query
from app.services.chat_helpers import (
    response_cache, sql_cache, pending_requests,
    session_histories,
    get_history, append_history, clear_history,
    call_openai, get_exchange_rates,
    is_safe_query, add_session_hints,
    apply_all_transforms, empty_message,
)
from app.services.stock_helpers import extract_stock_symbol, process_stock_query
from app.services.chat_prompts import SYSTEM_PROMPT, GENERAL_CHAT_PROMPT
from app.core.logger import get_logger

router = APIRouter()
logger = get_logger("chat")


# ============================================================
#  PRIVATE HELPERS
# ============================================================
def _is_numeric(val: Any) -> bool:
    try:
        float(val)
        return True
    except (ValueError, TypeError):
        return False


def _fmt(n: Any) -> str:
    if n is None:
        return "0"
    try:
        x = float(n)
    except (ValueError, TypeError):
        return str(n)
    if abs(x) >= 1e9:
        return f"{x / 1e9:.2f}B"
    if abs(x) >= 1e6:
        return f"{x / 1e6:.2f}M"
    if abs(x) >= 1e3:
        return f"{x:,.0f}"
    return str(int(x)) if x == int(x) else f"{x:.2f}"


def _best_label_key(keys: list[str], row: dict) -> str:
    """
    Choose the most human-readable label column.
    Priority:
      1. Non-numeric string columns  (CustomerName, CountryName, BranchCode…)
      2. Numeric columns that are NOT time/key dimensions
      3. Fall back to keys[0]
    """
    for k in keys:
        if not _is_numeric(row.get(k)):
            return k
    for k in keys:
        if not re.search(r"year|month|quarter|pk|(?<![a-z])id$", k, re.I):
            return k
    return keys[0]


# ============================================================
#  INSIGHT TOKEN FILLER
# ============================================================
def fill_insight_tokens(bullets: list[str], data: list[dict], chart_y_key: str | None) -> list[str]:
    if not data:
        return bullets

    keys = list(data[0].keys())
    label_key = _best_label_key(keys, data[0])

    has_year  = any("year"  in k.lower() for k in keys)
    has_month = any("month" in k.lower() for k in keys)
    MN = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul",
          "Aug", "Sep", "Oct", "Nov", "Dec"]

    if has_year and has_month:
        yk = next(k for k in keys if "year"  in k.lower())
        mk = next(k for k in keys if "month" in k.lower())
        # Sort by time BEFORE computing trend direction
        data = sorted(data, key=lambda r: (int(r.get(yk) or 0), int(r.get(mk) or 0)))
        data = [
            {
                **r,
                "_tl": (
                    f"{r[yk]}-"
                    f"{MN[int(r[mk])] if str(r[mk]).isdigit() and 0 < int(r[mk]) < 13 else r[mk]}"
                ),
            }
            for r in data
        ]
        label_key = "_tl"

    # Verify chart_y_key exists in result set
    if chart_y_key and chart_y_key in data[0] and data[0].get(chart_y_key) is not None:
        value_key = chart_y_key
    else:
        if chart_y_key and chart_y_key not in data[0]:
            logger.warning(
                f"chart_y_key '{chart_y_key}' not in result columns {keys} — falling back"
            )
        value_key = next(
            (k for k in keys if _is_numeric(data[0].get(k)) and k != label_key),
            keys[1] if len(keys) > 1 else keys[0],
        )

    vals  = [float(r.get(value_key) or 0) for r in data]
    total = sum(vals)
    avg   = total / (len(vals) or 1)

    def _row_label(i: int) -> str:
        return str(data[i].get(label_key, "—")) if i < len(data) else "—"

    def _row_val(i: int) -> str:
        return _fmt(vals[i]) if i < len(vals) else "0"

    top3s   = sum(vals[:3])
    top_pct = f"{round(vals[0] / total * 100)}%" if total and vals else "N/A"
    t3_pct  = f"{round(top3s / total * 100)}%"   if total          else "N/A"

    trend_label = "stable"
    if len(vals) >= 2:
        diff = vals[-1] - vals[0]
        pct  = abs(round(diff / vals[0] * 100)) if vals[0] else 0
        if diff > 0 and pct > 5:
            trend_label = f"increasing by {pct}%"
        elif diff < 0 and pct > 5:
            trend_label = f"decreasing by {pct}%"

    token_map = {
        "{{ROW_0_label}}": _row_label(0), "{{ROW_0_value}}": _row_val(0),
        "{{ROW_1_label}}": _row_label(1), "{{ROW_1_value}}": _row_val(1),
        "{{ROW_2_label}}": _row_label(2), "{{ROW_2_value}}": _row_val(2),
        "{{TOTAL_value}}": _fmt(total),
        "{{AVG_value}}":   _fmt(avg),
        "{{TOP_PCT}}":     top_pct,
        "{{TOP3_PCT}}":    t3_pct,
        "{{ROWS}}":        str(len(data)),
        "{{MIN_value}}":   _fmt(min(vals)) if vals else "0",
        "{{MAX_value}}":   _fmt(max(vals)) if vals else "0",
        "{{TREND}}":       trend_label,
        "{{ABOVE_AVG}}":   str(sum(1 for v in vals if v > avg)),
        "{{BELOW_AVG}}":   str(sum(1 for v in vals if v < avg)),
        "{{GAP_PCT}}": (
            f"{round((vals[0] - vals[1]) / (vals[1] or 1) * 100)}%"
            if len(vals) > 1 and vals[1]
            else "N/A"
        ),
    }

    result = []
    for b in bullets:
        s = b
        s = re.sub(
            r"\{\{ROW_(\d+)_label\}\}",
            lambda m: _row_label(int(m.group(1))),
            s,
        )
        # Case-insensitive value token match
        s = re.sub(
            r"\{\{ROW_(\d+)_(?i:value)\w*\}\}",
            lambda m: _row_val(int(m.group(1))),
            s,
        )
        s = re.sub(r"\{\{TOTAL_\w+\}\}",                _fmt(total),    s)
        s = re.sub(r"\{\{AVG_\w+\}\}",                  _fmt(avg),      s)
        s = re.sub(r"\{\{(?:COUNT|NUM|NUMBER)_\w+\}\}", str(len(data)), s)
        for tok, val in token_map.items():
            s = s.replace(tok, val)
        s = re.sub(r"\{\{[^}]+\}\}", "N/A", s)
        result.append(s)
    return result


# ============================================================
#  FALLBACK BULLET GENERATOR
# ============================================================
def generate_bullets(data: list[dict], question: str) -> list[str]:
    if not data:
        return []

    keys   = list(data[0].keys())
    has_yr = any("year"  in k.lower() for k in keys)
    has_mo = any("month" in k.lower() for k in keys)
    MN     = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

    l_key = _best_label_key(keys, data[0])
    v_key = next(
        (k for k in keys if _is_numeric(data[0].get(k)) and k != l_key),
        keys[1] if len(keys) > 1 else keys[0],
    )

    # Sort time-series data before trend direction comparison
    if has_yr and has_mo:
        yk = next((k for k in keys if "year"  in k.lower()), None)
        mk = next((k for k in keys if "month" in k.lower()), None)
        if yk and mk:
            data = sorted(data, key=lambda r: (int(r.get(yk) or 0), int(r.get(mk) or 0)))

    def get_label(r: dict) -> str:
        if has_yr and has_mo:
            yk2 = next((k for k in keys if "year"  in k.lower()), None)
            mk2 = next((k for k in keys if "month" in k.lower()), None)
            mi  = int(r[mk2]) if yk2 and mk2 and str(r[mk2]).isdigit() else 0
            return f"{r[yk2]}-{MN[mi] if 0 < mi < 13 else r[mk2]}"
        return str(r.get(l_key, "N/A"))

    vals   = [float(r.get(v_key) or 0) for r in data]
    total  = sum(vals)
    avg    = total / (len(vals) or 1)
    top    = get_label(data[0])
    top_v  = vals[0] if vals else 0
    p1     = round(top_v / total * 100) if total else 0
    sec    = get_label(data[1]) if len(data) > 1 else "others"
    gap    = round((top_v - vals[1]) / (vals[1] or 1) * 100) if len(vals) > 1 and vals[1] else 0
    above  = sum(1 for v in vals if v > avg)
    below  = sum(1 for v in vals if v < avg)
    risk   = "CRITICAL" if p1 > 50 else "HIGH" if p1 > 40 else "ELEVATED" if p1 > 30 else "MEDIUM"
    peak_i = vals.index(max(vals)) if vals else 0
    low_i  = vals.index(min(vals)) if vals else 0
    t_dir  = (
        "increasing" if vals and vals[-1] > vals[0]
        else "decreasing" if vals and vals[-1] < vals[0]
        else "stable"
    )

    if has_yr and has_mo:
        what = (
            f"WHAT: Revenue is {t_dir} — "
            f"peak {_fmt(max(vals))} in {get_label(data[peak_i])}, "
            f"lowest {_fmt(min(vals))} in {get_label(data[low_i])}. "
            f"Total {_fmt(total)} across {len(data)} months."
        )
    else:
        what = (
            f"WHAT: {top} leads with {_fmt(top_v)} — "
            f"{p1}% of total {_fmt(total)} across {len(data)} records."
        )

    return [
        what,
        f"WHY: {top} outperforms {sec} by {gap}%. Strong trade lanes, optimal transport mix, recurring high-value shipments.",
        f"IMPACT: {above} of {len(data)} exceed average {_fmt(avg)}. {below} underperformers drag overall results.",
        f"RISK: {risk} — {top} = {p1}% concentration. Customer churn = immediate {_fmt(top_v)} impact.",
        f"HOW TO IMPROVE: (1) Lock {top} with volume agreement. (2) Incentivise {sec}. (3) Audit bottom {below} for pricing leaks.",
        f"IMMEDIATE ACTION: Pull job-level breakdown for {top} — identify trade lanes driving {_fmt(top_v)}.",
    ]


# ============================================================
#  DB EXECUTE WITH RETRY
# ============================================================
def _query_timeout_ms(q: str) -> int:
    if re.search(r"GROUP BY[\s\S]+GROUP BY",      q, re.I): return 300_000
    if re.search(r"WITH\s*\(",                     q, re.I): return 300_000
    if len(re.findall(r"\bJOIN\b",                 q, re.I)) >= 2: return 280_000
    if re.search(r"ROW_NUMBER|RANK|DENSE_RANK",    q, re.I): return 240_000
    if re.search(r"GROUP BY",                      q, re.I) and re.search(r"HAVING", q, re.I): return 240_000
    if re.search(r"GROUP BY",                      q, re.I): return 240_000
    return 180_000


async def execute_with_retry(question: str, initial_query: str, max_retries: int = 2) -> dict:
    """
    Transform SQL once upfront, then retry with AI-repair on failure.
    - apply_all_transforms() runs before the loop (once for initial SQL)
    - is_safe_query() runs after transforms (sees canonical SQL)
    - add_session_hints() runs inside the loop (never duplicated on retry)
    - On repair: re-apply transforms to the fixed SQL
    """
    q = apply_all_transforms(initial_query, question)

    # Cache lookup uses whitespace-normalised key (case preserved)
    sql_key = re.sub(r"\s+", " ", q).strip()
    cached  = sql_cache.get(sql_key)
    if cached is not None:
        logger.info("SQL CACHE HIT — skipping DB call")
        return {"data": cached, "finalQuery": q}

    last_err: Exception | None = None

    for attempt in range(max_retries + 1):
        if not is_safe_query(q):
            raise ValueError("Generated query contains unsafe operations and was blocked.")

        final_q    = add_session_hints(q)
        timeout_ms = _query_timeout_ms(q)
        logger.info(f"SQL attempt {attempt + 1} — timeout: {timeout_ms // 1000}s")

        try:
            rows: list[dict] = await asyncio.to_thread(execute_query, final_q, timeout_ms)
            sql_cache.set(sql_key, rows)
            logger.info(f"SQL OK — {len(rows)} rows")
            return {"data": rows, "finalQuery": q}

        except Exception as err:
            last_err = err
            logger.warning(f"SQL attempt {attempt + 1} failed: {err}")
            if attempt < max_retries:
                is_timeout  = "timeout" in str(err).lower()
                fix_prompt  = (
                    "The query timed out on a 2.5M row table. "
                    "Simplify: remove subqueries, reduce joins, use simpler aggregations. "
                    "Keep the same intent. Return ONLY corrected SQL — no markdown, no explanation."
                    if is_timeout else
                    f"Fix this SQL Server T-SQL error.\n"
                    f"Error: {err}\n\n"
                    "Common causes:\n"
                    "- Aggregate (SUM/COUNT) in WHERE clause → move to HAVING\n"
                    "- SELECT alias used in WHERE/HAVING → repeat the full expression\n"
                    "- Missing GROUP BY column\n"
                    "Return ONLY the corrected SQL — no markdown, no explanation."
                )
                fixed = await call_openai([
                    {"role": "system", "content": fix_prompt},
                    {"role": "user",   "content": f"Question: {question}\n\nFailed SQL:\n{q}"},
                ])
                q = apply_all_transforms(fixed, question)
                sql_key = re.sub(r"\s+", " ", q).strip()
                logger.info("Retrying with AI-repaired SQL…")

    raise last_err or RuntimeError("execute_with_retry: all attempts failed")


# ============================================================
#  SINGLE CALL
# ============================================================
_DATA_RE = re.compile(
    # Supply chain domain terms
    r"\b(revenue|profit|cost|margin|shipment|freight|logistics|supply.?chain|"
    r"customer|supplier|vendor|carrier|transport|route|trade.?lane|"
    r"branch|warehouse|location|country|region|"
    r"product.?type|sku|defect|lead.?time|manufacturing|"
    # Analytics / report verbs
    r"top\s+\d+|highest|lowest|best|worst|rank|compare|breakdown|"
    r"trend|monthly|yearly|quarterly|growth|decline|loss|delay|"
    r"how\s+much|how\s+many|percentage|distribution|"
    r"report|chart|graph|dashboard|kpi|insight|analytic|"
    # General data analysis phrases
    r"analyse|analyze|analysis|overview|summary|summarize|summarise|"
    r"my\s+data|the\s+data|overall|all\s+data|entire\s+data|"
    r"what\s+does.*data|tell\s+me.*data|data.*say|"
    # Data question patterns
    r"show\s+me|give\s+me|what\s+is\s+the\s+(total|average|sum|count|revenue|profit|cost)|"
    r"which\s+(supplier|customer|product|location|carrier|route)|"
    r"total\s+(revenue|cost|profit|shipment|sales))\b",
    re.I,
)

# ============================================================
#  CURRENCY QUERY DETECTION
# ============================================================
_CURRENCY_RE = re.compile(
    r"\b(exchange\s*rate|currency|convert|usd|eur|gbp|inr|jpy|cny|aud|cad|sgd|aed|myr|hkd|"  
    r"dollar|euro|pound|rupee|yen|yuan|ringgit|dirham|franc|peso|won|"  
    r"how much is|what is.*rate|rate of|value of.*in|price of.*in)\b",
    re.I,
)

# Common currency codes to detect base currency from the question
_CURRENCY_CODES = [
    "usd", "eur", "gbp", "inr", "jpy", "cny", "aud", "cad", "sgd",
    "aed", "myr", "hkd", "chf", "krw", "brl", "mxn", "nok", "sek",
]

# Maps every name/nationality a user might type → ISO code
_CURRENCY_NAMES = {
    # Currency proper names
    "dollar":       "usd",
    "euro":         "eur",
    "pound":        "gbp",
    "rupee":        "inr",
    "yen":          "jpy",
    "yuan":         "cny",
    "renminbi":     "cny",
    "ringgit":      "myr",
    "dirham":       "aed",
    "franc":        "chf",
    "won":          "krw",
    "real":         "brl",
    "peso":         "mxn",
    "krona":        "sek",
    "krone":        "nok",
    "dinar":        "aed",
    # Nationalities / country adjectives
    "american":     "usd",
    "us":           "usd",
    "indian":       "inr",
    "chinese":      "cny",
    "japanese":     "jpy",
    "british":      "gbp",
    "european":     "eur",
    "australian":   "aud",
    "canadian":     "cad",
    "singapore":    "sgd",
    "singaporean":  "sgd",
    "emirates":     "aed",
    "emirati":      "aed",
    "uae":          "aed",
    "malaysian":    "myr",
    "malaysia":     "myr",
    "swiss":        "chf",
    "korean":       "krw",
    "south korean": "krw",
    "brazilian":    "brl",
    "mexican":      "mxn",
    "norwegian":    "nok",
    "swedish":      "sek",
    "hong kong":    "hkd",
    "hongkong":     "hkd",
}

# Major currencies we always show in the card
_DISPLAY_CURRENCIES = ["eur", "gbp", "inr", "jpy", "cny", "aud", "cad", "sgd", "aed", "myr"]

# Build a combined token pattern (codes + names) for "X to Y" matching
_ALL_CURRENCY_TOKENS = list(_CURRENCY_CODES) + list(_CURRENCY_NAMES.keys())
# Sort longest-first so multi-word names ("hong kong", "south korean") match before substrings
_ALL_CURRENCY_TOKENS.sort(key=len, reverse=True)


def _resolve_token(token: str) -> str | None:
    """Convert a name/nationality or ISO code → canonical ISO code."""
    t = token.lower().strip()
    if t in _CURRENCY_CODES:
        return t
    return _CURRENCY_NAMES.get(t)


def _find_to_pattern(lower: str):
    """
    Find 'X to Y' in the question where X/Y can be a code OR a name/nationality.
    Returns (base_code, target_code) or None.
    """
    pattern = (
        r"\b("
        + "|".join(re.escape(t) for t in _ALL_CURRENCY_TOKENS)
        + r")\s+to\s+("
        + "|".join(re.escape(t) for t in _ALL_CURRENCY_TOKENS)
        + r")\b"
    )
    m = re.search(pattern, lower)
    if m:
        base   = _resolve_token(m.group(1))
        target = _resolve_token(m.group(2))
        return base, target
    return None


def _detect_base_currency(question: str) -> str:
    """Pick the base (FROM) currency from the user's question; default USD."""
    lower = question.lower()
    result = _find_to_pattern(lower)
    if result:
        base, _ = result
        return base or "usd"
    # Fallback: first code found
    for code in _CURRENCY_CODES:
        if re.search(rf"\b{code}\b", lower):
            return code
    # Fallback: first name found
    for name, code in _CURRENCY_NAMES.items():
        if re.search(rf"\b{re.escape(name)}\b", lower):
            return code
    return "usd"


def _detect_target_currency(question: str, base: str) -> str | None:
    """Pick the target (TO) currency from the user's question, if specified."""
    lower = question.lower()
    result = _find_to_pattern(lower)
    if result:
        _, target = result
        return target if target and target != base else None
    return None


async def _handle_currency_query(question: str, session_id: str, language: str) -> dict:
    """
    Fetch live rates, build a Gemini prompt with real data,
    return a structured response with exchangeRates for the frontend card.
    """
    base   = _detect_base_currency(question)
    target = _detect_target_currency(question, base)
    logger.info(f"[{session_id}] Currency query detected — base={base.upper()} target={target.upper() if target else 'ALL'}")

    try:
        rates_data = await get_exchange_rates(base)
    except RuntimeError as exc:
        return {
            "response": f"Sorry, I couldn't fetch live exchange rates right now: {exc}",
            "intent": "CHAT",
            "query": None, "columns": [], "data": [], "chart": None,
            "insight": "", "bullets": [], "rowCount": 0, "exchangeRates": None,
        }

    all_rates: dict = rates_data.get(base, {})
    rate_date: str  = rates_data.get("date", "today")

    lower = question.lower()

    if target and target in all_rates:
        # User asked for a specific pair (e.g. "USD to INR") — show only that
        display_subset = {target: all_rates[target]}
    else:
        # No specific target — show all major currencies + any codes the user mentioned
        display_subset = {c: all_rates[c] for c in _DISPLAY_CURRENCIES if c in all_rates}
        for code in _CURRENCY_CODES:
            if re.search(rf"\b{code}\b", lower) and code != base and code not in display_subset:
                if code in all_rates:
                    display_subset[code] = all_rates[code]

    # ── Build reply text directly — NO Gemini call needed ────────────
    # Detect if user wants a specific conversion (e.g. "convert 100 usd to inr")
    amount_match = re.search(r"(\d[\d,]*\.?\d*)\s*(?:" + "|".join(_CURRENCY_CODES) + r"|\w+)", lower)
    amount = float(amount_match.group(1).replace(",", "")) if amount_match else None

    lines = [f"💱 Live Exchange Rates as of {rate_date} — Base: 1 {base.upper()}"]
    lines.append("")

    for c, v in display_subset.items():
        rate_str = (
            f"{v:,.2f}" if v >= 1
            else f"{v:.6f}"
        )
        lines.append(f"• 1 {base.upper()} = {rate_str} {c.upper()}")

    if amount and display_subset:
        lines.append("")
        lines.append(f"💰 Conversion for {amount:,.2f} {base.upper()}:")
        for c, v in display_subset.items():
            converted = amount * v
            lines.append(
                f"• {amount:,.2f} {base.upper()} = "
                + (f"{converted:,.2f}" if converted >= 1 else f"{converted:.6f}")
                + f" {c.upper()}"
            )

    lines.append("")
    lines.append(f"📅 Rates sourced from live market data ({rate_date})")
    reply = "\n".join(lines)

    # Build structured rate card for the frontend
    exchange_card = {
        "base": base.upper(),
        "date": rate_date,
        "rates": [
            {"currency": c.upper(), "rate": round(v, 4)}
            for c, v in display_subset.items()
        ],
    }

    append_history(session_id, "user",      question)
    append_history(session_id, "assistant", reply)

    return jsonable_encoder({
        "response":      reply,
        "intent":        "CURRENCY",
        "query":         None,
        "columns":       [],
        "data":          [],
        "chart":         None,
        "insight":       reply,
        "bullets":       [],
        "rowCount":      0,
        "exchangeRates": exchange_card,
    })


def clean_json_raw(raw: str) -> str:
    raw_clean = raw.strip()
    if raw_clean.startswith("```"):
        m = re.match(r"^```(?:json)?\s*\n", raw_clean, re.I)
        if m:
            raw_clean = raw_clean[len(m.group(0)):].strip()
        else:
            raw_clean = re.sub(r"^```(?:json)?\s*", "", raw_clean, flags=re.I).strip()
    if raw_clean.endswith("```"):
        raw_clean = raw_clean[:-3].strip()
    return raw_clean


async def single_call(
    message: str,
    history: list[dict],
    session_id: str = "",
    force_data: bool = False,
    force_general: bool = False,
) -> dict:
    if force_general:
        is_data = False
    elif force_data:
        is_data = True
    else:
        is_data = bool(_DATA_RE.search(message))

    if not is_data:
        general = (
            f"{GENERAL_CHAT_PROMPT}\n\n"
            f"Return ONLY valid JSON: {{\"intent\": \"CHAT\", \"reply\": \"your response\"}}"
        )
        # Build multi-turn messages for general chat
        msgs: list[dict] = [{"role": "system", "content": general}]
        for h in history[-12:]:  # last 6 exchanges
            role = "assistant" if h["role"] == "assistant" else "user"
            msgs.append({"role": role, "content": h["content"]})
        msgs.append({"role": "user", "content": message})
        raw = await call_openai(
            msgs,
            temperature=0.7,
            session_id=session_id,
            question=message,
        )
        try:
            parsed = json.loads(clean_json_raw(raw))
            return parsed
        except json.JSONDecodeError:
            # If Gemini returns plain text instead of JSON, wrap it
            return {"intent": "CHAT", "reply": raw.strip()}

    # Build multi-turn messages for data/SQL queries — include prior turns as context
    context_summary = ""
    if history:
        context_lines = []
        for h in history[-10:]:  # last 5 exchanges
            prefix = "User" if h["role"] == "user" else "Assistant"
            # Keep assistant messages concise — just first 200 chars to avoid bloat
            content = h["content"][:200] if h["role"] == "assistant" else h["content"]
            context_lines.append(f"{prefix}: {content}")
        context_summary = "\n".join(context_lines)

    system = (
        f"{SYSTEM_PROMPT}\n\n"
        f"CONVERSATION HISTORY (for reference):\n{context_summary}"
        if context_summary else SYSTEM_PROMPT
    )
    raw = await call_openai(
        [{"role": "system", "content": system},
         {"role": "user",   "content": message}],
        temperature=0.1,
        session_id=session_id,
        question=message,
    )

    try:
        parsed = json.loads(clean_json_raw(raw))
        # Do NOT strip SQL here — self_heal_sql() inside apply_all_transforms() handles it
        return parsed

    except json.JSONDecodeError:
        sql_raw = ""
        m = re.search(r"SELECT[\s\S]+", raw, re.I)
        if m:
            sql_raw = m.group(0)
            sql_raw = re.sub(r"```[\s\S]*?```", "", sql_raw)
            sql_raw = re.sub(
                r'\s*","(?:chart|insight|intent|assumed)[\s\S]*$', "", sql_raw
            )
            sql_raw = re.sub(r'\s*[}"]+\s*$', "", sql_raw).strip()

        insight = ["Data retrieved. Review the table below."]
        im = re.search(r'"insight"\s*:\s*\[([\s\S]+?)\]', raw)
        if im:
            try:
                insight = json.loads("[" + im.group(1) + "]")
            except json.JSONDecodeError:
                pass

        chart = {"type": "none", "title": "", "xKey": "", "yKey": ""}
        cm = re.search(r'"chart"\s*:\s*\{([^}]+)\}', raw)
        if cm:
            try:
                chart = json.loads("{" + cm.group(1) + "}")
            except json.JSONDecodeError:
                pass

        am = re.search(r'"assumed"\s*:\s*"([^"]+)"', raw)
        tm = re.search(r'"thought"\s*:\s*"([^"]+)"',  raw)

        return {
            "intent":  "DATA",
            "thought": tm.group(1) if tm else "",
            "assumed": am.group(1) if am else "",
            "sql":     sql_raw,
            "chart":   chart,
            "insight": insight,
        }


# ============================================================
#  MAIN ROUTE   POST /
# ============================================================
@router.post("")
async def chat_endpoint(request: Request):
    body          = await request.json()
    user_question = (body.get("message") or "").strip()
    session_id    = body.get("sessionId") or getattr(request.client, "host", None) or "default"
    mode          = body.get("mode", "auto")  # "data" | "general" | "auto"

    if not user_question:
        return JSONResponse(status_code=400, content={"error": "Message is required."})

    cache_key = f"{session_id}:{mode}:{user_question.lower().strip()}"

    cached = response_cache.get(cache_key)
    if cached:
        logger.info(f'CACHE HIT  session={session_id}  q="{user_question[:60]}"')
        return JSONResponse(content=cached)

    if cache_key in pending_requests:
        try:
            result = await asyncio.shield(pending_requests[cache_key])
            return JSONResponse(content=result)
        except (asyncio.CancelledError, Exception):
            pass  # Original task cancelled/failed — fall through and re-process

    logger.info(f'[{session_id}] "{user_question}"')
    history = get_history(session_id)

    async def _process() -> dict[str, Any]:
        # ── Currency shortcut (always, regardless of mode) ───────────
        if _CURRENCY_RE.search(user_question):
            return await _handle_currency_query(user_question, session_id, "en")

        # ── Stock shortcut ───────────
        _stock_triggers = ("stock", "share", "ticker", "nifty", "nasdaq", "s&p")
        _q_lower = user_question.lower()
        is_stock_query = any(t in _q_lower for t in _stock_triggers)
        stock_symbol = extract_stock_symbol(user_question)

        if stock_symbol or is_stock_query:
            if stock_symbol:
                stock_res = await process_stock_query(stock_symbol, user_question)
                if "error" not in stock_res:
                    reply = stock_res["reply"]
                    append_history(session_id, "user", user_question)
                    append_history(session_id, "assistant", reply)
                    return jsonable_encoder({
                        "response":      reply,
                        "intent":        stock_res["intent"],
                        "query":         None,
                        "columns":       list(stock_res["data"][0].keys()) if stock_res["data"] else [],
                        "data":          stock_res["data"],
                        "chart":         stock_res["chart"],
                        "insight":       reply,
                        "bullets":       [],
                        "rowCount":      len(stock_res["data"]),
                        "exchangeRates": None,
                    })
            elif is_stock_query and len(user_question.split()) <= 4:
                reply = (
                    "Please provide a stock ticker symbol or company name to analyze.\n\n"
                    "Examples:\n"
                    "• stock AAPL\n"
                    "• Tesla stock price\n"
                    "• analyze MSFT\n"
                    "• Reliance share price"
                )
                append_history(session_id, "user", user_question)
                append_history(session_id, "assistant", reply)
                return jsonable_encoder({
                    "response":      reply,
                    "intent":        "CHAT",
                    "query":         None,
                    "columns":       [],
                    "data":          [],
                    "chart":         None,
                    "insight":       reply,
                    "bullets":       [],
                    "rowCount":      0,
                    "exchangeRates": None,
                })

        # ── Mode routing ────────────────────────────────────────────
        # GENERAL mode: skip SQL entirely, go straight to general chat
        if mode == "general":
            result = await single_call(user_question, history, session_id=session_id, force_general=True)
            # Force non-data intent so we don't try to run SQL
            result["intent"] = result.get("intent") or "CHAT"
            if result["intent"] not in ("CHAT", "CLARIFY"):
                result["intent"] = "CHAT"
        # DATA mode: always attempt to run data/SQL, even for vague queries
        elif mode == "data":
            result = await single_call(user_question, history, session_id=session_id, force_data=True)
        # AUTO mode: use regex to decide
        else:
            result = await single_call(user_question, history, session_id=session_id)

        intent = result.get("intent", "DATA")

        if intent in ("CHAT", "CLARIFY"):
            reply = result.get("reply", "How can I help you with your freight data?")
            append_history(session_id, "user",      user_question)
            append_history(session_id, "assistant", reply)
            logger.info(f"[{session_id}] CHAT intent — replied")
            return jsonable_encoder({
                "response":      reply,
                "intent":        intent,
                "query":         None,
                "columns":       [],
                "data":          [],
                "chart":         None,
                "insight":       reply,
                "bullets":       [],
                "rowCount":      0,
                "exchangeRates": None,
            })


        sql_raw = (result.get("sql") or "").strip()
        if result.get("thought"):
            logger.info(f"REASONING: {result['thought']}")

        clean_check = re.sub(
            r"(SET\s+\w[^;]*;|--[^\n]*)",
            "",
            sql_raw,
            flags=re.I,
        ).strip()
        if not sql_raw or not re.match(r"(select|with)\b", clean_check, re.I):
            reply = (
                result.get("reply")
                or result.get("thought")
                or "I'm not sure how to query that — could you rephrase?"
            )
            logger.info(f"[{session_id}] No valid SQL — returning as CLARIFY")
            return {
                "response":  reply,
                "intent":    "CLARIFY",
                "query":     None,
                "columns":   [],
                "data":      [],
                "chart":     None,
                "insight":   reply,
                "bullets":   [],
                "rowCount":  0,
            }

        logger.info(f"RAW SQL FROM LLM:\n{sql_raw}")

        exec_result = await execute_with_retry(user_question, sql_raw)
        data        = exec_result["data"]
        final_query = exec_result["finalQuery"]

        raw_insight = result.get("insight", [])
        if isinstance(raw_insight, str):
            raw_insight = [raw_insight]
        elif not isinstance(raw_insight, list):
            raw_insight = [str(raw_insight)]

        is_generic = len(raw_insight) == 1 and "Data retrieved" in raw_insight[0]

        if data:
            insight_bullets = (
                generate_bullets(data, user_question)
                if is_generic
                else fill_insight_tokens(
                    raw_insight,
                    data,
                    (result.get("chart") or {}).get("yKey"),
                )
            )
        else:
            insight_bullets = raw_insight

        clean_bullets = [re.sub(r"\*\*(.+?)\*\*", r"\1", b) for b in insight_bullets]
        insight       = "\n".join(f"• {b}" for b in clean_bullets)
        assumed_txt   = f"Understood: {result['assumed']}\n\n" if result.get("assumed") else ""
        full_reply    = assumed_txt + (empty_message(user_question) if not data else insight)

        append_history(session_id, "user",      user_question)
        append_history(session_id, "assistant", insight)
        logger.info(f"[{session_id}] Done — intent={intent}  rows={len(data)}")

        return jsonable_encoder({
            "response":  full_reply,
            "query":     final_query,
            "columns":   list(data[0].keys()) if data else [],
            "data":      data,
            "chart":     result.get("chart") if data else None,
            "intent":    intent,
            "rowCount":  len(data),
            "assumed":   result.get("assumed") or None,
            "insight":   insight,        # formatted bullet string (backward-compat)
            "bullets":   clean_bullets,  # structured list for frontend rendering
        })

    task = asyncio.create_task(_process())
    pending_requests[cache_key] = task

    try:
        response = await task
        response_cache.set(cache_key, response)
        return JSONResponse(content=response)

    except Exception as err:
        logger.error(f"[{session_id}] ERROR: {err}", exc_info=True)
        err_msg  = str(err)
        wait_sec = int(getattr(err, "_rate_limit_wait_sec", 0) or 0)

        # Smart error categorization
        if wait_sec or "429" in err_msg:
            friendly = (
                "The AI provider is temporarily busy. "
                "Your request has been noted — please try again in a few seconds. "
                "Tip: shorter questions tend to process faster."
            )
        elif "unsafe" in err_msg:
            friendly = (
                "That request was blocked for security reasons. "
                "I can only run read-only queries on the database."
            )
        elif any(c in err_msg for c in ("502", "503", "timeout")):
            friendly = (
                "The AI service is temporarily unavailable. "
                "This is usually brief — please try again in 10-15 seconds."
            )
        elif "connection" in err_msg.lower() or "10061" in err_msg:
            friendly = (
                "Cannot reach the database. Please ensure SQL Server is running "
                "and accessible on port 1433."
            )
        else:
            friendly = (
                "I couldn't process that request. "
                'Try rephrasing, e.g.: "Show revenue by country" or "Top 10 customers".'
            )

        return JSONResponse(status_code=200, content={
            "error":        err_msg,
            "response":     friendly,
            "query":        None,
            "columns":      [],
            "data":         [],
            "chart":        None,
            "insight":      friendly,
            "bullets":      [],
        })

    finally:
        pending_requests.pop(cache_key, None)


# ============================================================
#  CLEAR ROUTE   POST /clear
# ============================================================
@router.post("/clear")
async def clear_chat(request: Request):
    body = await request.json()
    sid  = body.get("sessionId") or getattr(request.client, "host", None) or "default"
    clear_history(sid)                     # removes memory + disk file
    response_cache.clear_prefix(f"{sid}:")
    sql_cache.clear_prefix("")
    logger.info(f"Session cleared: {sid}")
    return {"message": "Conversation history and cache cleared."}


# ============================================================
#  HISTORY ROUTE   GET /history?sessionId=<id>
# ============================================================
@router.get("/history")
async def get_chat_history(sessionId: str = "default"):
    """Return the persisted conversation history for a session."""
    history = get_history(sessionId)
    return {"sessionId": sessionId, "history": history, "count": len(history)}


# ============================================================
#  DB WARMUP
# ============================================================
def _warmup() -> None:
    _time.sleep(3)
    try:
        execute_query("SELECT TOP 1 Product_type FROM dbo.supply_chain_data WITH (NOLOCK)", 10_000)
        logger.info("DB connection pool warmed up.")
    except Exception as exc:
        logger.warning(f"DB warmup skipped: {exc}")

threading.Thread(target=_warmup, daemon=True).start()