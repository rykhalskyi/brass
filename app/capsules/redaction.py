"""Minimal secret redaction for capsule text before persistence."""

from __future__ import annotations

import re

REDACTED = "[REDACTED]"

_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Common provider/API token shapes.
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    # Authorization headers, bearer tokens and key/value assignments.
    re.compile(r"(?i)\b(Authorization\s*:\s*(?:Bearer|Basic|Token)\s+)([^\s\"']+)"),
    re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]{8,})"),
    re.compile(
        r"(?i)\b((?:password|passwd|secret|token|api[_-]?key)\s*[:=]\s*[\"']?)"
        r"(?!(?:str|string|int|integer|bool|boolean|bytes|float|number|any|unknown|"
        r"object|list|dict|optional|none)\b)([^\s\"',;]+)"
    ),
    # PEM private key bodies.
    re.compile(
        r"(-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)(.*?)(-----END [A-Z0-9 ]*PRIVATE KEY-----)",
        re.DOTALL,
    ),
)


def redact_text(value: str) -> str:
    """Replace obvious secret values with a stable marker.

    Kept intentionally small and deterministic so it can run in the sandbox
    without external dependencies.
    """

    if not value:
        return value
    result = value
    for index, pattern in enumerate(_PATTERNS):
        if index == 0:
            result = pattern.sub(REDACTED, result)
        elif index == len(_PATTERNS) - 1:
            result = pattern.sub(lambda m: m.group(1) + REDACTED + m.group(3), result)
        elif pattern.groups >= 2:
            result = pattern.sub(lambda m: m.group(1) + REDACTED, result)
        else:
            result = pattern.sub(REDACTED, result)
    return result
