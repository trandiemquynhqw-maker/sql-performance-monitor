import hashlib
import re

_STRING = re.compile(r"N?'(?:''|[^'])*'", re.IGNORECASE)
_NUMBER = re.compile(r"(?<![\w@])[-+]?\d+(?:\.\d+)?(?!\w)")
_HEX = re.compile(r"0x[0-9a-f]+", re.IGNORECASE)
_SPACE = re.compile(r"\s+")
_PROC = re.compile(r"^\s*(?:exec(?:ute)?\s+)?(?:\[[^]]+\]\.){0,2}(\[[^]]+\]|[\w#$]+)", re.IGNORECASE)
_SP_EXEC = re.compile(r"\bsp_executesql\s+N?'((?:''|[^'])*)'", re.IGNORECASE | re.DOTALL)
_SP_PREPEXEC = re.compile(
    r"\bsp_prepexec\s+@?\w+\s+output\s*,\s*N?'(?:''|[^'])*'\s*,\s*N?'((?:''|[^'])*)'",
    re.IGNORECASE | re.DOTALL,
)


def _unwrap_statement(text: str) -> str:
    wrapped = _SP_EXEC.search(text) or _SP_PREPEXEC.search(text)
    if wrapped:
        return wrapped.group(1).replace("''", "'")
    return text


def safe_pattern(statement: str, object_name: str = "", query_hash: str = "", redact: bool = True) -> tuple[str, str]:
    text = _unwrap_statement((statement or "").strip())
    if not redact:
        if text:
            pattern = _SPACE.sub(" ", text).strip()
            if object_name and object_name.lower() not in {"sp_executesql", "sys.sp_executesql"}:
                pattern = f"PROC {object_name}: {pattern}"
            if len(pattern) > 4000:
                pattern = pattern[:3997] + "..."
        elif object_name and object_name.lower() not in {"sp_executesql", "sys.sp_executesql"}:
            pattern = f"PROC {object_name}"
        elif query_hash:
            pattern = f"QUERY_HASH {query_hash}"
        else:
            pattern = "UNKNOWN_QUERY"
    elif object_name and object_name.lower() not in {"sp_executesql", "sys.sp_executesql"}:
        pattern = f"PROC {object_name}"
    elif text:
        pattern = _HEX.sub("?", text)
        pattern = _STRING.sub("?", pattern)
        pattern = _NUMBER.sub("?", pattern)
        pattern = _SPACE.sub(" ", pattern).strip()
        if len(pattern) > 500:
            pattern = pattern[:497] + "..."
    elif query_hash:
        pattern = f"QUERY_HASH {query_hash}"
    else:
        pattern = "UNKNOWN_QUERY"
    identity_seed = query_hash or pattern.lower()
    identity = hashlib.sha256(identity_seed.encode("utf-8", errors="replace")).hexdigest()[:24]
    return pattern, identity


_CONTROL_PREFIX = re.compile(r"(?i)^(?:exec(?:ute)?\s+)?(?:sp_reset_connection|sp_unprepare)\b")


def classify_statement(statement: str, object_name: str = "") -> str:
    raw = (statement or "").strip()
    if _CONTROL_PREFIX.match(raw) or raw.upper().startswith("SELECT APPLOCK_MODE") or raw.upper().startswith("SELECT SERVERPROPERTY"):
        return "CONTROL"
    text = _unwrap_statement(raw)
    upper = text.upper()
    obj_lower = (object_name or "").strip().lower()
    if text == raw and ("SP_PREPEXEC" in upper or "SP_EXECUTESQL" in upper):
        # Wrapper present but the inner statement could not be extracted
        # (e.g. the SQL text itself is passed via a variable, not a literal).
        return "PREPARE"
    if obj_lower and obj_lower not in {"sp_executesql", "sys.sp_executesql"}:
        return "PROC"
    if upper.startswith("INSERT"):
        return "INSERT"
    if upper.startswith("UPDATE"):
        return "UPDATE"
    if upper.startswith("DELETE"):
        return "DELETE"
    if upper.startswith("WITH "):
        return "CTE"
    if upper.startswith("SELECT TOP"):
        return "SELECT_TOP"
    if upper.startswith("SELECT") and "NULL AS" in upper:
        return "SELECT_ORM"
    if upper.startswith("SELECT"):
        return "SELECT"
    if not text:
        return "UNKNOWN"
    return "OTHER"


def normalize_for_matching(text: str) -> str:
    """Best-effort re-redaction of an already-captured, full-parameter
    statement, so it can be compared against Query Store's own parameterised
    text for approximate correlation. Not guaranteed to match Query Store's
    internal normalisation rules exactly — it is a similarity aid, not proof
    of identity."""
    t = (text or "").strip()
    stripped = re.match(r"^PROC\s+[^\s:]+:\s*(.*)$", t, re.DOTALL)
    if stripped:
        t = stripped.group(1)
    t = _unwrap_statement(t)
    t = _HEX.sub("?", t)
    t = _STRING.sub("?", t)
    t = _NUMBER.sub("?", t)
    t = _SPACE.sub(" ", t).strip().lower()
    return t


def is_excluded(event_text: str, patterns: list[str]) -> bool:
    lowered = event_text.lower()
    return any(p.strip().lower() in lowered for p in patterns if p.strip())

