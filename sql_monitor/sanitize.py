import hashlib
import re

_STRING = re.compile(r"N?'(?:''|[^'])*'", re.IGNORECASE)
_NUMBER = re.compile(r"(?<![\w@])[-+]?\d+(?:\.\d+)?(?!\w)")
_HEX = re.compile(r"0x[0-9a-f]+", re.IGNORECASE)
_SPACE = re.compile(r"\s+")
_PROC = re.compile(r"^\s*(?:exec(?:ute)?\s+)?(?:\[[^]]+\]\.){0,2}(\[[^]]+\]|[\w#$]+)", re.IGNORECASE)
_SP_EXEC = re.compile(r"\bsp_executesql\s+N?'((?:''|[^'])*)'", re.IGNORECASE | re.DOTALL)


def safe_pattern(statement: str, object_name: str = "", query_hash: str = "") -> tuple[str, str]:
    text = (statement or "").strip()
    wrapped = _SP_EXEC.search(text)
    if wrapped:
        text = wrapped.group(1).replace("''", "'")
    if object_name and object_name.lower() not in {"sp_executesql", "sys.sp_executesql"}:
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


def is_excluded(event_text: str, patterns: list[str]) -> bool:
    lowered = event_text.lower()
    return any(p.strip().lower() in lowered for p in patterns if p.strip())

