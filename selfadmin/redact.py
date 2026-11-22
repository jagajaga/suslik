# SPDX-License-Identifier: AGPL-3.0-only
"""Strip anything that looks like a credential or an address from text before the assistant sees it.

Two layers: every value of the secrets files this process can read is masked literally (the
strongest rule: it does not depend on what a key looks like), then patterns for the usual token
shapes, `key=value` pairs with a telling key, URL credentials and e-mail addresses.
"""
from __future__ import annotations

import re

MASK = "[redacted]"
MIN_LITERAL = 8

def _harmless(key: str, value: str) -> bool:
    """`token: expired`, `secret: missing`, the health key `gtoken:<label>`: a status word after
    a telling key is not a credential."""
    return key.lower() == "gtoken" or bool(re.fullmatch(r"[a-z_-]{1,20}", value))


_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), MASK),
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"), MASK),                      # Telegram bot token
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"), MASK),                              # OpenAI/Anthropic/DeepSeek
    (re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), MASK),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), MASK),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), MASK),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), MASK),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"), MASK),
    (re.compile(r"\bya29\.[A-Za-z0-9._-]{10,}"), MASK),                          # Google access token
    (re.compile(r"\b1//[A-Za-z0-9_-]{20,}"), MASK),                              # Google refresh token
    (re.compile(r"\bGOCSPX-[A-Za-z0-9_-]{10,}"), MASK),                          # Google client secret
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}"), MASK),   # JWT
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + MASK),
    (re.compile(r"(://)[^/\s:@]{1,64}:[^/\s@]{1,256}@"), r"\1" + MASK + "@"),    # URL credentials
    (re.compile(r"(?i)\b([A-Za-z0-9_.-]*(?:passw(?:or)?d|passphrase|secret|token|api[_-]?key|"
                r"authorization|credential|cookie|session[_-]?id)[A-Za-z0-9_.-]*)"
                r"(\"?\s*[=:]\s*)(\"[^\"\n]{1,512}\"|'[^'\n]{1,512}'|[^\s,;&]{1,512})"),
     lambda m: m.group(0) if _harmless(m.group(1), m.group(3)) else m.group(1) + m.group(2) + MASK),
    (re.compile(r"\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+\b"), "[email]"),
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), MASK),                                 # long hex
    (re.compile(r"(?<![A-Za-z0-9_/+=.-])[A-Za-z0-9_+-]{40,}={0,2}(?![A-Za-z0-9_/+=.-])"), MASK),
]


class Redactor:
    def __init__(self, literals=()):
        # longest first, so a value that contains another is masked whole
        self.literals = sorted({v for v in literals if isinstance(v, str) and len(v) >= MIN_LITERAL},
                               key=len, reverse=True)

    def text(self, s: str) -> str:
        for value in self.literals:
            if value in s:
                s = s.replace(value, MASK)
        for pattern, repl in _PATTERNS:
            s = pattern.sub(repl, s)
        return s

    def deep(self, obj):
        """The same structure with every string (keys too) redacted."""
        if isinstance(obj, str):
            return self.text(obj)
        if isinstance(obj, dict):
            return {self.text(str(k)): self.deep(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.deep(v) for v in obj]
        return obj


def cap(s: str, limit: int) -> str:
    """The last `limit` characters, marked when something was cut."""
    if len(s) <= limit:
        return s
    return f"[... {len(s) - limit} characters cut ...]\n" + s[-limit:]
