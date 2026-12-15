"""Best-effort redaction for diagnostic text and structured output."""

import re

REDACTED = "[REDACTED]"
_TOKEN = re.compile(
    r"(?i)(?<![a-z0-9])(?:sk-[a-z0-9_-]+|gh[pousr]_[a-z0-9_]+|github_pat_[a-z0-9_]+)"
)
_BEARER = re.compile(r"(?i)(\bbearer[ \t]+)[^\s,;\"'<>]+")
_KEY = (
    r"(?:x[-_]antigravity[-_]csrf[-_]token|antigravity[-_]csrf[-_]token|"
    r"(?:[a-z0-9]+[-_])*(?:api[-_]?key|token|secret|password)|authorization)"
)
_SECRET_KEY = re.compile(_KEY, re.IGNORECASE)
_ASSIGNMENT = re.compile(
    rf"""(?ix)
    (?P<prefix>\b{_KEY}\b["']?[ \t]*[:=][ \t]*)
    (?P<value>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?:bearer[ \t]+|basic[ \t]+)?[^\s,;&"'}}]+)
    """
)


def sanitize(text: str) -> str:
    def replace(match: re.Match) -> str:
        value = match["value"]
        quote = value[0] if value[0] in "\"'" else ""
        return match["prefix"] + quote + REDACTED + quote

    text = _ASSIGNMENT.sub(replace, text)
    text = _BEARER.sub(r"\1" + REDACTED, text)
    return _TOKEN.sub(REDACTED, text)


def sanitize_data(value):
    """Redact before JSON encoding so quoted secrets cannot escape matching."""
    if isinstance(value, dict):
        return {
            sanitize(key): REDACTED if _SECRET_KEY.fullmatch(key) else sanitize_data(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_data(item) for item in value]
    return sanitize(value) if isinstance(value, str) else value
