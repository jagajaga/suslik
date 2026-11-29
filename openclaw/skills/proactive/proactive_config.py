# SPDX-License-Identifier: AGPL-3.0-only
"""Owner controls for the proactive features (morning brief, promises, nudges, meeting digest).

One small JSON file, openclaw/proactive/config.json (the gateway sees /home/node/.openclaw/proactive).
Missing keys fall back to DEFAULTS, so the file only ever holds what the owner changed.
Stdlib only, Python 3.11-compatible.
"""
import json
import os
import re
import tempfile
from pathlib import Path

import sys
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

FEATURES = ("brief", "promises", "nudges", "digest")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

DEFAULTS = {
    "brief": {"enabled": True, "time": "08:30",
              # first meeting before time + margin -> brief the evening before at evening_time
              "evening_time": "21:00", "early_margin_min": 60},
    "promises": {"enabled": True},
    "nudges": {"enabled": True, "day": "sun", "time": "18:00", "max": 3},
    "digest": {"enabled": True},
    "tz": "auto",                    # "auto" = Google Calendar time zone setting, else an IANA name
    "tz_account": settings.get("GOOGLE_PRIMARY_ACCOUNT"),   # whose calendar setting "auto" follows
    "fallback_tz": settings.get("OWNER_TZ", "UTC"),
    "llm_daily_budget_usd": 1.0,
    "nudge_exclude": [],             # person ids never to suggest
}


def state_dir() -> Path:
    if os.environ.get("PROACTIVE_DIR"):
        return Path(os.environ["PROACTIVE_DIR"])
    container = Path("/home/node/.openclaw")
    if container.is_dir():
        return container / "proactive"
    return Path(settings.openclaw_home(Path(__file__).resolve().parents[3])) / "proactive"


def config_path() -> Path:
    return state_dir() / "config.json"


def _merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load(path=None) -> dict:
    p = Path(path) if path else config_path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    return _merge(DEFAULTS, raw if isinstance(raw, dict) else {})


def _raw(p: Path) -> dict:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def update(changes: dict, path=None) -> dict:
    """Merge `changes` into the stored overrides atomically; returns the effective config."""
    p = Path(path) if path else config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = _merge(_raw(p), changes)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".config.")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(raw, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, p)
    return load(p)


def parse_time(s: str) -> str:
    """'8' / '8:30' / '08.30' / '8am' / '6pm' / '18h' -> 'HH:MM'. Raises ValueError."""
    t = s.strip().lower().replace(" ", "")
    m = re.fullmatch(r"(\d{1,2})(?:[:.h](\d{2}))?h?(am|pm)?", t)
    if not m:
        raise ValueError("can't read a time from " + repr(s))
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        raise ValueError("not a time of day: " + repr(s))
    return "%02d:%02d" % (h, mi)
