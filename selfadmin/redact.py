# SPDX-License-Identifier: AGPL-3.0-only
"""Strip anything that looks like a credential or an address from text before the assistant sees it.

Two layers: every value of the secrets files this process can read is masked literally (the
strongest rule: it does not depend on what a key looks like), then patterns for the usual token
shapes, HTTP credential headers, `key=value` pairs whose key names a secret the configuration
knows (secrets.template.env, the secrets files) or whose value looks generated, URL credentials
and e-mail addresses. No word list: which keys tell is read from the configuration.
"""
from __future__ import annotations

import collections
import math
import os
import re

MASK = "[redacted]"
MIN_LITERAL = 8

def _harmless(key: str, value: str) -> bool:
    """`token: expired`, `secret: missing`, the health key `gtoken:<label>`: a status word after
    a telling key is not a credential; nor is the NAME of a setting (`?key=OPENAI_API_KEY`)."""
    return key.lower() == "gtoken" or bool(re.fullmatch(r"[a-z_-]{1,20}|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+", value))


def _parts(name: str) -> list[str]:
    """A key's words: `ANTHROPIC_API_KEY`, `apiKey`, `x-api-key` -> ['anthropic', 'api', 'key']."""
    return [p.lower() for p in re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", name or "")]


def entropy(value: str) -> float:
    """Shannon entropy in bits per character."""
    if not value:
        return 0.0
    n = len(value)
    return -sum(c / n * math.log2(c / n) for c in collections.Counter(value).values())


def secret_shaped(value: str) -> bool:
    """A value that looks generated rather than written: it holds a run of 16 or more letters and digits
    of mixed kinds (two of lower, upper, digits) about as varied as a run that long can be. Dates, paths,
    URLs, ids in groups and words have shorter runs or repeat their characters too much to pass."""
    v = (value or "").strip("\"'[]")
    if len(re.sub(r"[^0-9a-fA-F]", "", v)) >= 32 and re.fullmatch(r"[0-9a-fA-F]+(?:-[0-9a-fA-F]+)+", v):
        return True                      # 128 bits in groups (a UUID): as random as the long-hex rule's values
    for run in re.findall(r"[A-Za-z0-9]{16,}", v):
        kinds = sum(bool(re.search(p, run)) for p in (r"[a-z]", r"[A-Z]", r"\d"))
        if kinds >= 2 and entropy(run) >= 0.8 * math.log2(min(len(run), 64)):
            return True
    return False


def _env_names(path: str, shaped_only: bool) -> list[str]:
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                m = re.match(r"^\s*#?\s*([A-Z][A-Z0-9_]*)=(.*)$", line)
                if m and (not shaped_only or secret_shaped(m.group(2).strip())):
                    out.append(m.group(1))
    except OSError:
        pass
    return out


def telling_keys(root: str | None = None) -> tuple[frozenset, frozenset]:
    """Which key names announce a credential, from configuration rather than a word list:
    the names in secrets.template.env (every secret the product takes), the names in the secrets
    files whose values look generated, and the secret fields of a login (vaults.base.Credentials).
    Returns (pairs, singles): the last two words of each name ('api key', 'bot token'), and the
    last word of each ('key', 'token', 'secret'), which stand for a secret on their own unless a
    setting that is not secret ends with it too (config/instance.example.env: `TELEGRAM_OWNER_ID`)."""
    from .vaults.base import Credentials
    root = root or os.environ.get("SELFADMIN_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    names = _env_names(os.path.join(root, "secrets.template.env"), False)
    for f in ("secrets.env", ".env"):
        names += _env_names(os.path.join(root, f), True)
    pairs, singles = set(), set()
    for n in set(names):
        p = _parts(n)
        if len(p) >= 2:
            pairs.add(" ".join(p[-2:]))
        if p:
            singles.add(p[-1])
    public = {(_parts(n) or [""])[-1] for n in _env_names(os.path.join(root, "config", "instance.example.env"), False)}
    singles -= public
    singles |= {k for k in Credentials("u", "p", "t").fill() if k != "username"}
    return frozenset(pairs), frozenset(singles)


_TELLING: tuple[frozenset, frozenset] | None = None


def telling(key: str) -> bool:
    global _TELLING
    if _TELLING is None:
        _TELLING = telling_keys()
    pairs, singles = _TELLING
    p = _parts(key)
    return any(" ".join(p[i:i + 2]) in pairs for i in range(len(p) - 1)) or any(w in singles for w in p)


def _pair(m: re.Match) -> str:
    key, sep, value = m.group(1), m.group(2), m.group(3)
    if _harmless(key, value.strip("\"'")):
        return m.group(0)
    if telling(key) or secret_shaped(value):
        return key + sep + MASK
    if value[:1] in "\"'" and len(value) > 2:       # a value may hold pairs of its own (a message, a URL's query)
        return key + sep + value[0] + _PAIR.sub(_pair, value[1:-1]) + value[-1]
    return key + sep + _PAIR.sub(_pair, value) if len(value) > 1 else m.group(0)


_PAIR = re.compile(r"(\b[A-Za-z][A-Za-z0-9_.-]{0,63})(\"?\s*[=:]\s*)(\"[^\"\n]{1,512}\"|'[^'\n]{1,512}'|[^\s,;&]{1,512})")


# HTTP headers that carry credentials (RFC 9110 Authorization/Proxy-Authorization, RFC 6265 Cookie/Set-Cookie).
_HEADERS = re.compile(r"(?im)^(\s*(?:proxy-)?authorization|\s*(?:set-)?cookie)(\s*:\s*)(.+)$")
_HEADER_FIELDS = re.compile(r"(?i)([\"']?\b(?:proxy-)?authorization|[\"']?\b(?:set-)?cookie)([\"']?\s*[:=]\s*)"
                            r"(\[[^\]\n]{0,2000}\]|\"[^\"\n]{0,2000}\"|'[^'\n]{0,2000}'|[^\s,;&]+)")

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
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + MASK),     # HTTP auth schemes
    (_HEADERS, lambda m: m.group(1) + m.group(2) + MASK),
    (_HEADER_FIELDS, lambda m: m.group(1) + m.group(2) + MASK),
    (re.compile(r"(://)[^/\s:@]{1,64}:[^/\s@]{1,256}@"), r"\1" + MASK + "@"),    # URL credentials
    # key=value / key: value / "key": "value", masked when the key names a credential (telling) or the
    # value looks generated (secret_shaped)
    (None, _pair),                                                              # _PAIR, below
    (re.compile(r"\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+\b"), "[email]"),
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), MASK),                                 # long hex
    (re.compile(r"(?<![A-Za-z0-9_/+=.-])[A-Za-z0-9_+-]{40,}={0,2}(?![A-Za-z0-9_/+=.-])"), MASK),
]


_PATTERNS = [(_PAIR if p is None else p, r) for p, r in _PATTERNS]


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
