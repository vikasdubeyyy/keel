"""Redaction of secret-shaped text.

Everything that reaches the model's messages, the run log, or a saved output file passes through
redact() first. Patterns are deliberately broad: a false positive costs a little context, a false
negative leaks a credential. Profiles can add patterns (AgentProfile.redact_patterns).

Kept linear-time: no nested quantifiers; every pattern is anchored on a fixed literal or a word
boundary.
"""

from __future__ import annotations

import functools
import os
import re

_WORD_CHARS = r"[A-Za-z0-9_.\-]"
_KEYWORDS = r"(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credentials?)"

# (kind, pattern, replacement). Replacements keep any non-secret context (keys, schemes, hosts).
_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    ("private-key", re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:.*?-----END [A-Z0-9 ]*PRIVATE KEY-----|.*\Z)",
        re.DOTALL), "[REDACTED:private-key]"),
    ("aws", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED:aws]"),
    ("github", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}"), "[REDACTED:github]"),
    ("github", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}"), "[REDACTED:github]"),
    ("api-key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}"), "[REDACTED:api-key]"),
    ("slack", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"), "[REDACTED:slack]"),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{5,}\.eyJ[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{10,}"),
     "[REDACTED:jwt]"),
    ("bearer", re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/\-]+=*"), r"\1[REDACTED:bearer]"),
    ("url", re.compile(r"(\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s:/@]+:)[^\s@/]+(@)"),
     r"\1[REDACTED:url]\2"),
    ("xml", re.compile(r"(?i)(<(password|passphrase|privateKey|secret|token)>)[^<]*(</\2>)"),
     r"\1[REDACTED:xml]\3"),
    ("key-value", re.compile(
        rf"(?i)\b({_WORD_CHARS}*{_KEYWORDS}{_WORD_CHARS}*)(\s*[=:]\s*)(\"[^\"\n]*\"|'[^'\n]*'|[^\s,;]+)"),
     r"\1\2[REDACTED:secret]"),
]

_SECRET_ENV_NAME = re.compile(r"(?i)(KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH)")
MIN_ENV_SECRET_LEN = 8


def secret_env_name(name: str) -> bool:
    return bool(_SECRET_ENV_NAME.search(name))


@functools.lru_cache(maxsize=32)
def _compile_extra(patterns: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p) for p in patterns)


def redact(text: str, extra: tuple[str, ...] = ()) -> str:
    if not text:
        return text
    for _, pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    for pattern in _compile_extra(tuple(extra)):
        text = pattern.sub("[REDACTED:profile]", text)
    # Exact values of secret-named variables in OUR environment (e.g. the model API key).
    for name, value in os.environ.items():
        if len(value) >= MIN_ENV_SECRET_LEN and secret_env_name(name) and value in text:
            text = text.replace(value, "[REDACTED:env]")
    return text
