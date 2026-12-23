"""Minimal secret redaction for capsule text before persistence.

Only high-confidence token shapes, auth headers and literal-looking secret
assignments are rewritten. Normal source expressions (``token = os.environ[...]``,
``self.password = get_password()``, type annotations, conditionals) are left
untouched so evidence remains identical to repository source lines.
"""

from __future__ import annotations

import re

REDACTED = "[REDACTED]"

_KNOWN_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(Authorization\s*:\s*(?:Bearer|Basic|Token)\s+)([^\s\"']+)"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]{8,})")
_QUOTED_ASSIGN_RE = re.compile(
    r"""(?i)\b((?:password|passwd|secret|token|api[_-]?key)\s*[:=]\s*["'])"""
    r"""([^"'\n]{4,})(["'])"""
)
_UNQUOTED_ASSIGN_RE = re.compile(
    r"(?i)\b((?:password|passwd|secret|token|api[_-]?key)\s*=\s*)"
    r"([A-Za-z0-9~+/=-]{6,})(?![\w.(\[])"
)
_PEM_RE = re.compile(
    r"(-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)(.*?)(-----END [A-Z0-9 ]*PRIVATE KEY-----)",
    re.DOTALL,
)


def _unquoted_replacement(match: re.Match[str]) -> str:
    value = match.group(2)
    # Do not rewrite uppercase constants or expression-like values; only
    # simple literal-looking secret assignments in prose/config snippets.
    if value.isupper():
        return match.group(0)
    return f"{match.group(1)}{REDACTED}"


def redact_text(value: str) -> str:
    """Replace obvious secret values with a stable marker.

    Kept intentionally small and deterministic so it can run in the sandbox
    without external dependencies.
    """

    if not value:
        return value
    result = value
    for pattern in _KNOWN_TOKEN_PATTERNS:
        result = pattern.sub(REDACTED, result)
    result = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", result)
    result = _BEARER_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", result)
    result = _PEM_RE.sub(lambda m: f"{m.group(1)}{REDACTED}{m.group(3)}", result)
    result = _QUOTED_ASSIGN_RE.sub(
        lambda m: f"{m.group(1)}{REDACTED}{m.group(3)}", result
    )
    result = _UNQUOTED_ASSIGN_RE.sub(_unquoted_replacement, result)
    return result
