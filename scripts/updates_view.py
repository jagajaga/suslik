# SPDX-License-Identifier: AGPL-3.0-only
"""Settings > Updates in the apps: which release this server runs, the newest one, and what changed.

suslik-connect answers it (`GET /v1/updates`, scripts/connector.py) and the Suslik server passes it
on as `GET /api/v1/updates` (suslik/docs/API.md "Updates"). The running release and commit are read
live from the checkout, so they are right just after an update; the newest release, the change logs
and the time of the check come from the daily update-check job (scripts/update-check.py,
update-status.json). Read only: nothing here updates anything. Stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time

STALE_S = 3 * 86400            # the job runs daily; three days without a check means it does not run
SECTIONS = ("new", "fixed", "security")
TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
MAX_LINES, MAX_TEXT = 40, 300
UPDATE_NOW = "Updating from the app is not available yet: a new release is installed on the server, as its update guide says."


def _git(root: str, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, timeout=20, check=False)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _version(tag) -> tuple[int, ...] | None:
    m = TAG.match(str(tag or ""))
    return tuple(int(x) for x in m.groups()) if m else None


def _tag(text) -> str | None:
    """update-status.json writes "1.2.0" (or "?"); the apps show "v1.2.0"."""
    text = str(text or "")
    return f"v{text}" if re.fullmatch(r"\d+\.\d+\.\d+", text) else (text if _version(text) else None)


def _release(r: dict) -> dict | None:
    if not isinstance(r, dict) or not _version(r.get("version")):
        return None
    date = r.get("date")
    out = {"version": r["version"], "date": date if isinstance(date, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", date) else None}
    for k in SECTIONS:
        items = r.get(k) if isinstance(r.get(k), list) else []
        out[k] = [str(i)[:MAX_TEXT] for i in items if isinstance(i, str) and i.strip()][:MAX_LINES]
    return out


def load_status(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def view(root: str, status: dict, now: float | None = None) -> dict:
    """The server part of `GET /api/v1/updates`."""
    now = time.time() if now is None else now
    comp = (status.get("components") or {}).get("suslik") or {}
    running_tag = _git(root, "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*.[0-9]*.[0-9]*", "--exclude", "*-*")
    running_v = _version(running_tag)
    latest = _tag(comp.get("latest"))
    latest_v = _version(latest)
    newer = bool(latest_v) and (running_v is None or running_v < latest_v)
    releases = [r for r in map(_release, comp.get("releases") or []) if r]
    releases.sort(key=lambda r: _version(r["version"]), reverse=True)
    changes = [r for r in releases if newer and (running_v is None or _version(r["version"]) > running_v)
               and _version(r["version"]) <= latest_v]
    current = next((r for r in releases if running_v and _version(r["version"]) == running_v), None)
    checked = status.get("checked_at")
    checked = float(checked) if isinstance(checked, (int, float)) and checked > 0 else None
    if checked is None:
        problem = "never_checked"
    elif comp.get("error") or now - checked > STALE_S:
        problem = "check_failed"
    else:
        problem = None
    return {
        "running": f"v{'.'.join(map(str, running_v))}" if running_v else "untagged",
        "commit": _git(root, "rev-parse", "--short", "HEAD") or None,
        "latest": latest,
        "newer": newer,
        "checkedAt": int(checked) if checked else None,
        "problem": problem,
        "changes": changes,
        "current": current,
        "updateNow": {"available": False, "detail": UPDATE_NOW},
    }


def status_file() -> str:
    return os.path.join(os.environ.get("MYBOT_STATE_DIR") or os.path.expanduser("~/.local/state/suslik"),
                        "update-status.json")
