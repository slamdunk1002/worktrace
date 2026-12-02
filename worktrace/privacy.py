"""Centralized sensitive-data detection and redaction for WorkTrace."""

from __future__ import annotations

import re
from typing import List, Tuple

# Patterns used both for boolean detection and targeted redaction.
# Each entry is (compiled_regex, replacement_template_or_callable).
_REDACTION_RULES: List[Tuple[re.Pattern[str], object]] = [
    # PEM private key headers/blocks
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    # Well-known API key prefixes
    (
        re.compile(
            r"\b(?:"
            r"sk-[A-Za-z0-9_-]{16,}"
            r"|ghp_[A-Za-z0-9]{16,}"
            r"|gho_[A-Za-z0-9]{16,}"
            r"|github_pat_[A-Za-z0-9_]{20,}"
            r"|AIza[A-Za-z0-9_-]{20,}"
            r"|AKIA[0-9A-Z]{16}"
            r"|xox[baprs]-[A-Za-z0-9-]{10,}"
            r")\b"
        ),
        "[REDACTED_KEY]",
    ),
    # JWT tokens (3 base64url segments starting with eyJ)
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED_JWT]",
    ),
    # Authorization headers (Bearer / Basic / Token)
    (
        re.compile(r"(Authorization\s*:\s*(?:Bearer|Basic|Token)\s+)\S+", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
    # URLs with embedded credentials: scheme://user:pass@host
    (
        re.compile(
            r"((?:https?|postgres(?:ql)?|mysql|redis|mongodb(?:\+srv)?|amqp|ftp|ftps)://[^:\s/@]+:)([^@\s/]+)(@)",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]\3",
    ),
    # Key/value assignments for secrets (env vars, JSON/YAML/Python/CLI flags)
    (
        re.compile(
            r"((?:api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|token|secret|password|passwd|pwd)"
            r"""\s*(?:=|:)\s*["']?)([^\s"',;}\]]+)""",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # CLI credential flags: curl -u user:pass / --user user:pass / mysql -psecret / --password=secret
    (
        re.compile(r"(\bcurl\b[^\n]*?\s(?:-u|--user)\s+)\S+", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(\bmysql\b[^\n]*?\s(?:-p|--password=))(\S+)", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
]

# Extra command-only patterns (do not necessarily contain an inline value to redact,
# e.g. interactive password tools).
_SENSITIVE_ONLY_PATTERNS: List[re.Pattern[str]] = [
    re.compile(r"\b(?:sshpass|passwd|chpasswd)\b", re.IGNORECASE),
]

SECRET_PATTERNS: List[re.Pattern[str]] = [pat for pat, _ in _REDACTION_RULES] + _SENSITIVE_ONLY_PATTERNS


def is_sensitive_text(text: str) -> bool:
    """Return True if text appears to contain secrets, tokens, or credential commands."""
    if not text:
        return False
    return any(pat.search(text) for pat in SECRET_PATTERNS)


def redact_secrets(text: str) -> str:
    """Replace sensitive tokens, passwords, and private keys with [REDACTED] placeholders."""
    if not text:
        return text
    out = text
    for pat, repl in _REDACTION_RULES:
        out = pat.sub(repl, out)
    return out
