"""
chat_helpers.py
───────────────
LRU cache, Gemini API calls, SQL transforms, shared state.

FIXES:
  - auto_fix_where_aggregates(): detects and moves SUM/COUNT/AVG from WHERE
    to HAVING automatically before the query even hits the DB
  - add_isnull(): excludes window functions (OVER clause) — BUG 10
  - validate_and_patch_sql(): country filter never silently dropped — BUG 11
  - apply_all_transforms(): correct pipeline order — BUG 12
  - sql_cache key: whitespace-only normalisation, case preserved — BUG 13
  - enforce_top_limit(): properly handles CTEs — BUG 9
"""

import os
import re
import time
import json
import sqlparse
import math
import asyncio
from pathlib import Path
from collections import OrderedDict
from typing import Any

import httpx
from app.core.config import settings
from app.core.logger import get_logger, log_tokens

logger = get_logger("helpers")


# ============================================================
#  LRU CACHE
# ============================================================
class LRUCache:
    """TTL-based LRU cache. Safe for asyncio single-threaded use."""

    def __init__(self, max_size: int, ttl_ms: int):
        self._map: OrderedDict[str, dict] = OrderedDict()
        self.max_size = max_size
        self.ttl_ms = ttl_ms

    def get(self, key: str) -> Any | None:
        item = self._map.get(key)
        if item is None:
            return None
        if (time.time() * 1000) - item["ts"] > self.ttl_ms:
            self._map.pop(key, None)
            return None
        self._map.move_to_end(key)
        return item["val"]

    def set(self, key: str, val: Any) -> None:
        if len(self._map) >= self.max_size and key not in self._map:
            self._map.popitem(last=False)
        self._map.pop(key, None)
        self._map[key] = {"val": val, "ts": time.time() * 1000}
        self._map.move_to_end(key)

    def delete(self, key: str) -> None:
        self._map.pop(key, None)

    def clear_prefix(self, prefix: str) -> None:
        for k in [k for k in list(self._map) if k.startswith(prefix)]:
            self._map.pop(k, None)


# Shared singleton caches
response_cache   = LRUCache(500, 10 * 60 * 1000)
sql_cache        = LRUCache(300,  3 * 60 * 1000)
pending_requests: dict[str, asyncio.Task] = {}


# ============================================================
#  SESSION HISTORY  (in-memory + file-backed persistence)
# ============================================================
MAX_HISTORY_TURNS = 20   # 10 user+assistant pairs kept per session

_HISTORY_DIR = Path(__file__).parent.parent.parent / "session_data"
_HISTORY_DIR.mkdir(exist_ok=True)

session_histories: dict[str, list[dict]] = {}


def _history_path(sid: str) -> Path:
    """Return the JSON file path for a session."""
    safe = re.sub(r"[^\w\-]", "_", sid)[:80]
    return _HISTORY_DIR / f"{safe}.json"


def _load_history_from_disk(sid: str) -> list[dict]:
    try:
        p = _history_path(sid)
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data[-MAX_HISTORY_TURNS:]
    except Exception:
        pass
    return []


def _save_history_to_disk(sid: str, history: list[dict]) -> None:
    try:
        _history_path(sid).write_text(
            json.dumps(history, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


def get_history(sid: str) -> list[dict]:
    if sid not in session_histories:
        session_histories[sid] = _load_history_from_disk(sid)
    return session_histories[sid]


def append_history(sid: str, role: str, content: str) -> None:
    h = get_history(sid)
    h.append({"role": role, "content": content})
    if len(h) > MAX_HISTORY_TURNS:
        del h[: len(h) - MAX_HISTORY_TURNS]
    _save_history_to_disk(sid, h)


def clear_history(sid: str) -> None:
    """Remove session history from memory and disk."""
    session_histories.pop(sid, None)
    try:
        _history_path(sid).unlink(missing_ok=True)
    except Exception:
        pass


# ============================================================
#  GEMINI API CONFIG
# ============================================================
from dotenv import load_dotenv
load_dotenv(override=True)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL   = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
EXCHANGE_API_URL = os.getenv(
    "EXCHANGE_API_URL",
    "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1",
)

if not GEMINI_API_KEY:
    logger.warning("GEMINI_API_KEY not set.")
else:
    logger.info(f"Gemini API config loaded. Model: {GEMINI_MODEL}")

_key_available_at: float = 0.0
MIN_GAP_MS = 800
_last_request_time: float = 0.0


def _mark_rate_limited(wait_sec: int) -> None:
    global _key_available_at
    _key_available_at = time.time() * 1000 + wait_sec * 1000
    logger.warning(f"Gemini key rate-limited for {wait_sec}s")


def _parse_wait_sec(body: str) -> int:
    m = (
        re.search(r"try again in (\d+\.?\d*)s", body, re.I)
        or re.search(r"retryDelay.*?(\d+\.?\d*)s", body, re.I)
        or re.search(r"(\d+\.?\d*)\s*s(?:econds?)?", body, re.I)
    )
    raw = float(m.group(1)) if m else 0.0
    if raw > 1000:
        raw /= 1000
    return min(math.ceil(raw) + 2 if raw > 0 else 35, 65)


async def _throttle() -> None:
    global _last_request_time
    wait = max(0.0, _last_request_time + MIN_GAP_MS - time.time() * 1000)
    if wait > 0:
        await asyncio.sleep(wait / 1000)
    _last_request_time = time.time() * 1000


def _build_gemini_contents(messages: list[dict]) -> list[dict]:
    """
    Convert OpenAI-style [{role, content}] messages to Gemini contents format.
    System messages are prepended as a user turn with a clear label.
    """
    contents = []
    system_parts = []

    for msg in messages:
        role    = msg.get("role", "user")
        content = msg.get("content", "")

        if role == "system":
            system_parts.append(content)
        elif role == "assistant":
            if system_parts:
                # Flush accumulated system context as first user turn
                contents.append({"role": "user",  "parts": [{"text": "\n\n".join(system_parts)}]})
                contents.append({"role": "model", "parts": [{"text": "Understood."}]})
                system_parts = []
            contents.append({"role": "model", "parts": [{"text": content}]})
        else:  # user
            if system_parts:
                contents.append({"role": "user", "parts": [{"text": "\n\n".join(system_parts) + "\n\n" + content}]})
                system_parts = []
            else:
                contents.append({"role": "user", "parts": [{"text": content}]})

    # If only system messages with no user follow-up
    if system_parts:
        contents.append({"role": "user", "parts": [{"text": "\n\n".join(system_parts)}]})

    return contents


# ============================================================
#  GEMINI API CALL  (drop-in replacement for call_openai)
# ============================================================
async def call_openai(
    messages: list[dict],
    temperature: float = 0.0,
    session_id: str = "",
    question: str = "",
) -> str:
    """
    Call the Gemini generateContent REST endpoint.
    Keeps the same signature as the old Groq-based call_openai so all
    callers work without modification.
    """
    global _key_available_at
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )

    contents = _build_gemini_contents(messages)

    payload = {
        "contents": contents,
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": 2048,
        },
    }

    max_attempts = 3
    last_error: Exception | None = None
    last_wait_sec = 30

    for attempt in range(max_attempts):
        cool_ms = max(0.0, _key_available_at - time.time() * 1000)
        if cool_ms > 0:
            # Wait a short time (max 5s) then retry — don't hang for 60s
            short_wait = min(cool_ms / 1000, 5.0)
            logger.warning(f"Key cooling — waiting {short_wait:.1f}s (of {cool_ms/1000:.0f}s cooldown)")
            await asyncio.sleep(short_wait)

        await _throttle()

        try:
            async with httpx.AsyncClient(timeout=45.0) as client:
                resp = await client.post(
                    endpoint,
                    headers={"Content-Type": "application/json"},
                    json=payload,
                )

            if resp.status_code == 429:
                logger.warning(f"Gemini 429 Rate Limit hit (attempt {attempt+1}/{max_attempts})")
                wait_sec = _parse_wait_sec(resp.text)
                last_wait_sec = wait_sec
                _mark_rate_limited(wait_sec)
                err = RuntimeError(f"Rate limited — retry in {wait_sec}s")
                err._rate_limit_wait_sec = wait_sec
                last_error = err
                if attempt < max_attempts - 1:
                    await asyncio.sleep(min(wait_sec, 8))  # short backoff, max 8s
                continue

            if resp.status_code in (500, 502, 503):
                logger.warning(f"Gemini {resp.status_code} on attempt {attempt + 1}")
                await asyncio.sleep((attempt + 1) * 3)
                last_error = RuntimeError(f"Service unavailable: {resp.status_code}")
                continue

            resp.raise_for_status()
            data = resp.json()

            # Extract text from Gemini response structure
            candidates = data.get("candidates", [])
            if not candidates:
                raise RuntimeError(f"Gemini returned no candidates: {data}")

            text = candidates[0]["content"]["parts"][0]["text"].strip()

            # Clear cooldown on success
            _key_available_at = 0.0

            # Log token usage if available
            usage = data.get("usageMetadata", {})
            if usage:
                log_tokens(
                    model=GEMINI_MODEL,
                    input_tokens=usage.get("promptTokenCount", 0),
                    output_tokens=usage.get("candidatesTokenCount", 0),
                    total_tokens=usage.get("totalTokenCount", 0),
                    session_id=session_id,
                    question=question,
                )

            return text

        except httpx.TimeoutException as err:
            logger.warning(f"Gemini timeout on attempt {attempt + 1}")
            last_error = err
            if attempt < max_attempts - 1:
                await asyncio.sleep((attempt + 1) * 2)
                continue
            raise

        except httpx.HTTPStatusError as err:
            last_error = err
            raise

    if last_error is not None:
        if not hasattr(last_error, "_rate_limit_wait_sec"):
            last_error._rate_limit_wait_sec = last_wait_sec
        raise last_error

    raise RuntimeError("call_openai: exhausted retries with no result")


# ============================================================
#  CURRENCY EXCHANGE RATE HELPER
# ============================================================
async def get_exchange_rates(base_currency: str = "usd") -> dict:
    """
    Fetch live exchange rates from the configured EXCHANGE_API_URL.
    Returns a dict like {"date": "2024-01-01", "usd": {"eur": 0.92, ...}}
    Raises RuntimeError on failure.
    """
    base = base_currency.lower()
    url  = f"{EXCHANGE_API_URL}/currencies/{base}.json"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url)
        resp.raise_for_status()
        data = resp.json()
        logger.info(f"Exchange rates fetched for base={base}")
        return data
    except Exception as exc:
        logger.error(f"Exchange rate fetch failed: {exc}")
        raise RuntimeError(f"Could not fetch exchange rates: {exc}") from exc


# ============================================================
#  SQL SAFETY CHECK  (sqlparse AST + regex defense-in-depth)
# ============================================================
_DANGEROUS_KEYWORDS = frozenset([
    "DROP", "DELETE", "UPDATE", "INSERT", "ALTER", "TRUNCATE",
    "EXEC", "EXECUTE", "CREATE", "MERGE", "GRANT", "REVOKE",
    "SHUTDOWN", "BACKUP", "RESTORE", "OPENROWSET", "OPENDATASOURCE",
    "BULK", "DBCC",
])

_DANGEROUS_RE = re.compile(
    r"\b(" + "|".join(_DANGEROUS_KEYWORDS) + r"|xp_\w+|sp_\w+)\b", re.I
)


def is_safe_query(q: str) -> bool:
    """Defense-in-depth SQL safety: sqlparse AST + regex + prefix check."""
    # 1. Strip allowed SET preambles
    stripped = re.sub(r"SET\s+NOCOUNT\s+ON\s*;?", "", q, flags=re.I)
    stripped = re.sub(
        r"SET\s+TRANSACTION\s+ISOLATION\s+LEVEL\s+READ\s+UNCOMMITTED\s*;?",
        "", stripped, flags=re.I,
    )
    stripped = re.sub(r"SET\s+ARITHABORT\s+ON\s*;?", "", stripped, flags=re.I).strip()

    # 2. Must start with SELECT or WITH (CTE)
    s = stripped.lower().strip()
    if not (s.startswith("select") or s.startswith("with")):
        return False
    if s.startswith("with") and "select" not in s:
        return False

    # 3. Regex blacklist (catches comments + obfuscation)
    if _DANGEROUS_RE.search(stripped):
        logger.warning(f"SQL blocked by regex: {stripped[:120]}")
        return False

    # 4. sqlparse AST: reject if any parsed statement is not a SELECT/unknown
    try:
        parsed = sqlparse.parse(stripped)
        for stmt in parsed:
            stype = stmt.get_type()
            if stype and stype.upper() not in ("SELECT", "UNKNOWN"):
                logger.warning(f"SQL blocked by AST — statement type: {stype}")
                return False
    except Exception:
        pass  # If sqlparse fails, fall through to regex-only

    return True


# ============================================================
#  SQL TRANSFORMS
# ============================================================

def self_heal_sql(q: str) -> str:
    """Strip markdown fences and JSON leakage from LLM output."""
    q = re.sub(r"```sql|```", "", q, flags=re.I).strip()

    json_leak = re.match(
        r'^(SELECT[\s\S]+?(?:ORDER BY|GROUP BY|HAVING|WHERE)[\s\S]+?)\s*","(?:chart|insight|intent)',
        q,
        re.I,
    )
    if json_leak:
        q = json_leak.group(1).strip()
    q = re.sub(r'\s*","(?:chart|insight|intent|assumed)[\s\S]*$', "", q).strip()

    # Convert MySQL LIMIT → T-SQL TOP
    lm = re.search(r"LIMIT\s+(\d+)", q, re.I)
    if lm:
        n = lm.group(1)
        q = re.sub(r"LIMIT\s+\d+", "", q, flags=re.I)
        if not re.search(r"SELECT\s+TOP\s+\d+", q, re.I):
            q = re.sub(r"^SELECT\s+", f"SELECT TOP {n} ", q, count=1, flags=re.I)

    # Remove double-nested ISNULL
    q = re.sub(
        r"ISNULL\(ISNULL\(([^,]+),\s*0\),\s*0\)",
        r"ISNULL(\1, 0)",
        q,
        flags=re.I,
    )
    return q.strip()


def auto_fix_where_aggregates(q: str) -> str:
    """
    Detect aggregate functions used inside a WHERE clause and automatically
    move them to a HAVING clause. This is the #1 runtime error cause (error 147):
    'An aggregate may not appear in the WHERE clause unless it is in a subquery...'

    Strategy:
      1. Find a WHERE clause that contains SUM/COUNT/AVG/MIN/MAX
      2. Split its conditions into row-level (safe for WHERE) and
         aggregate conditions (must move to HAVING)
      3. Rebuild the query with row-level conditions in WHERE and
         aggregate conditions appended to HAVING (or created if absent)
    """
    # Quick check — if no aggregate functions present at all, skip
    if not re.search(r"\b(SUM|COUNT|AVG|MIN|MAX)\s*\(", q, re.I):
        return q

    # Find WHERE clause boundaries
    # Pattern: WHERE <conditions> (GROUP BY | ORDER BY | HAVING | end-of-string)
    where_match = re.search(
        r"\bWHERE\b([\s\S]+?)(?=\b(?:GROUP\s+BY|ORDER\s+BY|HAVING|OPTION)\b|$)",
        q,
        re.I,
    )
    if not where_match:
        return q

    where_body = where_match.group(1)

    # Check if any aggregate appears in the WHERE body
    if not re.search(r"\b(SUM|COUNT|AVG|MIN|MAX)\s*\(", where_body, re.I):
        return q

    logger.warning("auto_fix_where_aggregates: detected aggregate in WHERE — auto-fixing to HAVING")

    # Split conditions on top-level AND/OR (not inside parentheses)
    # We tokenise by scanning char-by-char to respect parenthesis depth
    row_conditions: list[str] = []
    agg_conditions: list[str] = []

    depth = 0
    current = ""
    i = 0
    text = where_body.strip()

    while i < len(text):
        ch = text[i]
        if ch == '(':
            depth += 1
            current += ch
        elif ch == ')':
            depth -= 1
            current += ch
        elif depth == 0:
            # Check for top-level AND / OR
            upper = text[i:].upper()
            if upper.startswith("AND ") or upper.startswith("AND\n"):
                cond = current.strip()
                if cond:
                    if re.search(r"\b(SUM|COUNT|AVG|MIN|MAX)\s*\(", cond, re.I):
                        agg_conditions.append(cond)
                    else:
                        row_conditions.append(cond)
                current = ""
                i += 4
                continue
            elif upper.startswith("OR ") or upper.startswith("OR\n"):
                # OR-split aggregates are tricky; wrap the whole clause in HAVING as-is
                # rather than risk changing semantics
                if re.search(r"\b(SUM|COUNT|AVG|MIN|MAX)\s*\(", text, re.I):
                    # Move entire WHERE body to HAVING
                    agg_conditions = [text]
                    row_conditions = []
                    break
                current += ch
            else:
                current += ch
        else:
            current += ch
        i += 1

    # Flush the last condition
    cond = current.strip()
    if cond:
        if re.search(r"\b(SUM|COUNT|AVG|MIN|MAX)\s*\(", cond, re.I):
            agg_conditions.append(cond)
        else:
            row_conditions.append(cond)

    if not agg_conditions:
        return q  # Nothing actually needed moving

    # Rebuild WHERE clause (row-level only)
    new_where = ""
    if row_conditions:
        new_where = "WHERE " + "\n  AND ".join(row_conditions)
    # If no row conditions remain, remove WHERE entirely

    # Build HAVING addition
    having_addition = "\n  AND ".join(agg_conditions)

    # Reconstruct query
    # Replace old WHERE block
    q_before_where = q[: where_match.start()]
    q_after_where  = q[where_match.end():]

    having_match = re.search(r"\bHAVING\b([\s\S]+?)(?=\b(?:ORDER\s+BY|OPTION)\b|$)", q_after_where, re.I)

    if having_match:
        # Append to existing HAVING
        existing_having = having_match.group(1).strip()
        new_having = f"HAVING {existing_having}\n  AND {having_addition}"
        q_after_where = (
            q_after_where[: having_match.start()]
            + new_having
            + q_after_where[having_match.end():]
        )
    else:
        # Insert HAVING before GROUP BY or ORDER BY or at end
        insert_before = re.search(r"\b(ORDER\s+BY|OPTION)\b", q_after_where, re.I)
        if insert_before:
            pos = insert_before.start()
            q_after_where = (
                q_after_where[:pos].rstrip()
                + f"\nHAVING {having_addition}\n"
                + q_after_where[pos:]
            )
        else:
            q_after_where = q_after_where.rstrip() + f"\nHAVING {having_addition}"

    rebuilt = q_before_where + (new_where + "\n" if new_where else "") + q_after_where
    logger.info(f"auto_fix_where_aggregates: rebuilt SQL:\n{rebuilt.strip()}")
    return rebuilt.strip()


def fix_table_name(q: str) -> str:
    """Normalise table references to dbo.supply_chain_data."""
    q = re.sub(
        r"\bFROM\s+(?:dbo\.)?(?:WBI_AIData|SampleData|EIS_BI_Data|supply_chain_data)\b",
        "FROM dbo.supply_chain_data",
        q,
        flags=re.I,
    )
    # Remove pre-existing NOLOCK hints — session hints set READ UNCOMMITTED globally
    q = re.sub(r"\s*WITH\s*\(\s*NOLOCK\s*\)", "", q, flags=re.I)
    return q


def add_isnull(q: str) -> str:
    """
    Wrap bare SUM(col) with ISNULL — but NOT window-function SUM(col) OVER(...).
    Negative lookahead (?!\\s*OVER) prevents breaking: SUM(col) OVER(PARTITION BY ...)
    """
    q = re.sub(
        r"\bSUM\s*\(\s*(?!ISNULL\b)(\w+)\s*\)(?!\s*OVER\s*\()",
        r"SUM(ISNULL(\1, 0))",
        q,
        flags=re.I,
    )
    # Wrap revenue–cost expression (idempotent)
    q = re.sub(
        r"SUM\(ISNULL\(Revenue_generated,\s*0\)\)\s*-\s*SUM\(ISNULL\(Costs,\s*0\)\)(?!\s*\))",
        "(SUM(ISNULL(Revenue_generated,0)) - SUM(ISNULL(Costs,0)))",
        q,
        flags=re.I,
    )
    return q


def fix_trend_sql(q: str) -> str:
    """Monthly trend queries (no-op for supply_chain_data as it lacks date columns)."""
    return q


COUNTRY_MAP = [
    {"terms": ["usa", "united states", "america"],            "like": "United States", "extra": "USA"},
    {"terms": ["uk", "united kingdom", "britain", "england"], "like": "United Kingdom"},
    {"terms": ["uae", "dubai", "emirates"],                   "like": "United Arab Emirates"},
    {"terms": ["india"],                  "like": "India"},
    {"terms": ["china", "prc"],           "like": "China"},
    {"terms": ["australia"],              "like": "Australia"},
    {"terms": ["singapore"],              "like": "Singapore"},
    {"terms": ["germany"],                "like": "Germany"},
    {"terms": ["malaysia"],               "like": "Malaysia"},
    {"terms": ["hong kong"],              "like": "Hong Kong"},
    {"terms": ["japan"],                  "like": "Japan"},
    {"terms": ["france"],                 "like": "France"},
    {"terms": ["netherlands", "holland"], "like": "Netherlands"},
    {"terms": ["canada"],                 "like": "Canada"},
    {"terms": ["new zealand"],            "like": "New Zealand"},
]


def validate_and_patch_sql(q: str, question: str) -> str:
    """
    Inject country filters and fix HAVING aliases.
    Country filter is never silently dropped — fallback appends to end of SQL.
    """
    lower = question.lower()

    for entry in COUNTRY_MAP:
        if not any(t in lower for t in entry["terms"]):
            continue

        already = (
            bool(re.search(r"Location\s*(like|=)", q, re.I))
        )
        if not already:
            extra  = entry.get("extra")
            clause = (
                f"(Location LIKE '%{entry['like']}%' OR Location LIKE '%{extra}%')"
                if extra
                else f"Location LIKE '%{entry['like']}%'"
            )

            has_where     = bool(re.search(r"\bWHERE\b", q, re.I))
            has_group_etc = bool(re.search(r"\b(GROUP BY|HAVING|ORDER BY)\b", q, re.I))

            if has_where:
                if has_group_etc:
                    q = re.sub(
                        r"\b(GROUP BY|HAVING|ORDER BY)\b",
                        lambda m: f"AND {clause}\n{m.group(0)}",
                        q,
                        count=1,
                        flags=re.I,
                    )
                else:
                    q = q.rstrip().rstrip(";") + f"\nAND {clause}"
            else:
                if has_group_etc:
                    q = re.sub(
                        r"\b(GROUP BY|HAVING|ORDER BY)\b",
                        lambda m: f"WHERE {clause}\n{m.group(0)}",
                        q,
                        count=1,
                        flags=re.I,
                    )
                else:
                    q = q.rstrip().rstrip(";") + f"\nWHERE {clause}"
        break

    # Fix bare HAVING Profit / Revenue aliases → full expressions
    q = re.sub(
        r"HAVING\s+Profit\s*([<>=!]+)\s*([\d.-]+)",
        lambda m: (
            f"HAVING (SUM(ISNULL(Revenue_generated,0)) - SUM(ISNULL(Costs,0))) {m.group(1)} {m.group(2)}"
        ),
        q,
        flags=re.I,
    )
    q = re.sub(
        r"HAVING\s+Revenue_generated\s*([<>=!]+)\s*([\d.-]+)",
        lambda m: (
            f"HAVING SUM(ISNULL(Revenue_generated,0)) {m.group(1)} {m.group(2)}"
        ),
        q,
        flags=re.I,
    )
    return q


def enforce_top_limit(q: str) -> str:
    """
    Cap all SELECT TOP values at 1000.
    Add TOP 500 to bare non-aggregated SELECTs that have no TOP at all.
    Handles CTEs correctly — does not bail out early.
    """
    # Cap any existing TOP > 1000
    def _cap(m: re.Match) -> str:
        return "SELECT TOP 1000" if int(m.group(1)) > 1000 else m.group(0)

    q = re.sub(r"SELECT\s+TOP\s+(\d+)", _cap, q, flags=re.I)

    has_cte       = bool(re.search(r"WITH\s+\w+\s+AS\s*\(", q, re.I))
    has_group     = bool(re.search(r"GROUP BY", q, re.I))
    has_agg       = bool(re.search(r"\b(SUM|COUNT|AVG|MAX|MIN)\s*\(", q, re.I))
    outer_has_top = bool(re.search(r"SELECT\s+TOP\s+\d+", q, re.I))

    if not outer_has_top and not has_group and not has_agg:
        if has_cte:
            # Add TOP to the final SELECT that comes after the CTE closing paren
            q = re.sub(
                r"\)\s*(SELECT\s+(?!TOP\s+\d+))",
                lambda m: ")\n" + re.sub(r"SELECT\s+", "SELECT TOP 500 ", m.group(1), count=1, flags=re.I),
                q,
                count=1,
                flags=re.I,
            )
        else:
            q = re.sub(r"^SELECT\s+", "SELECT TOP 500 ", q, count=1, flags=re.I)

    return q


def add_query_hints(q: str) -> str:
    """Append OPTION hints for query speed if not already present."""
    if not re.search(r"OPTION\s*\(", q, re.I):
        q = q.rstrip().rstrip(";") + "\nOPTION (FAST 100, MAXDOP 4)"
    return q


def add_session_hints(q: str) -> str:
    """Prepend session-level SET statements. Called once per DB execution, not in transforms."""
    if "READ UNCOMMITTED" in q:
        return q
    prefix = (
        "SET NOCOUNT ON;\n"
        "SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;\n"
        "SET ARITHABORT ON;\n"
    )
    return prefix + q


def apply_all_transforms(q: str, question: str) -> str:
    """
    Apply all SQL transforms in the correct order.

    Pipeline:
      1. self_heal_sql            — strip markdown/JSON leakage
      2. fix_table_name           — canonical table name before anything touches columns
      3. auto_fix_where_aggregates — move SUM/COUNT from WHERE → HAVING (error 147 prevention)
      4. fix_trend_sql            — add FinancialYear before add_isnull wraps those cols
      5. add_isnull               — wrap bare SUMs (window-fn safe)
      6. validate_and_patch_sql   — country filter + HAVING alias fix
      7. enforce_top_limit        — row cap
      8. add_query_hints          — OPTION hints last

    NOTE: add_session_hints is NOT here — it is called once per DB execution
    inside execute_with_retry to avoid duplicate SET statements on retries.
    """
    q = self_heal_sql(q)
    q = fix_table_name(q)
    q = auto_fix_where_aggregates(q)   # ← catches error 147 before DB sees it
    q = fix_trend_sql(q)
    q = add_isnull(q)
    q = validate_and_patch_sql(q, question)
    q = enforce_top_limit(q)
    q = add_query_hints(q)
    return q


def empty_message(q: str) -> str:
    return (
        f'No data found for: "{q}"\n\n'
        "Try:\n"
        '- Broader date range\n'
        '- Different spelling (e.g. "Sea" not "Ocean")\n'
        '- Rephrase: "show revenue by branch" or "top 10 customers"'
    )