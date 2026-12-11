#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Automatic updates of a server made from a release (setup page or setup.sh), as root.

    auto_update.py enable [--tz ZONE]   install and start the nightly timer (suslik-auto-update.timer)
    auto_update.py disable              stop it and remove it
    auto_update.py status               on or off, and the last run's result
    auto_update.py run                  what the timer runs: update to the newest release, if there is one

`run` downloads the newest release's setup.sh of the server's channel (UPDATE_CHANNEL, docs/UPDATES.md "Channels"):
stable, github.com/<repo>/releases/latest/download/setup.sh (never a draft or a pre-release); upstream, the newest
published release, pre-releases (every build of main) included. It runs it with `update`. That setup.sh carries its own release's tarball
checksum; it updates only to a newer release, refuses on a changed release file, waits for nothing that is
running, and keeps the way back (scripts/update_release.py, docs/INSTALL.md "Updating"). Nothing happens when the
server already runs the newest release. A backup that is still running is waited for (up to BACKUP_WAIT): the
update stops the scheduler, which would stop the backup with it. The result of each run is kept in STATUS (one
JSON object).

The timer runs at 05:45 in the owner's time zone (the backup runs at 04:30), with up to 30 minutes of random delay
so that servers do not all fetch at once, and catches up after the machine was off (Persistent=true).

Only for a release install: a git checkout updates with `git pull && ./install`, and `enable` says so.
Stdlib only; commands are injected (tests/test_auto_update.py).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.environ.get("SUSLIK_UPDATE_REPO", "jagajaga/suslik")
UNIT = "suslik-auto-update"
SYSTEMD = "/etc/systemd/system"
PRIVATE = "/var/lib/suslik-setup.private"
STATUS = os.path.join(PRIVATE, "auto-update.json")
TZ_RE = re.compile(r"[A-Za-z0-9_+/-]{1,64}")
BACKUP_WAIT = 6 * 3600
BACKUP_POLL = 300


class NotHere(Exception):
    """Automatic updates cannot work on this checkout; the message says why and what to do instead."""


def release_install(root: str) -> None:
    if os.path.exists(os.path.join(root, ".git")):
        raise NotHere("this server runs from a git checkout: update it with `git pull && ./install`")
    if not os.path.isfile(os.path.join(root, "MANIFEST.sha256")) or not os.path.isfile(os.path.join(root, "VERSION")):
        raise NotHere("this server was not made from a release (no MANIFEST.sha256 or VERSION)")


def units(root: str, tz: str) -> dict[str, str]:
    """The two unit files. `tz` goes into the calendar spec; one systemd does not know is left out (UTC)."""
    when = "*-*-* 05:45:00" + (f" {tz}" if tz and TZ_RE.fullmatch(tz) and os.path.exists(
        os.path.join("/usr/share/zoneinfo", tz)) else "")
    script = os.path.join(root, "scripts", "auto_update.py")
    return {
        f"{UNIT}.service": (
            "[Unit]\n"
            "Description=Suslik: update to the newest release\n"
            "After=network-online.target docker.service\n"
            "Wants=network-online.target\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"ExecStart=/usr/bin/env python3 {script} run\n"
            "Nice=10\n"
            "IOSchedulingClass=idle\n"),
        f"{UNIT}.timer": (
            "[Unit]\n"
            "Description=Suslik: look for a new release every night\n\n"
            "[Timer]\n"
            f"OnCalendar={when}\n"
            "RandomizedDelaySec=30min\n"
            "Persistent=true\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"),
    }


def enable(root: str, tz: str, run, systemd_dir: str = SYSTEMD) -> None:
    release_install(root)
    for name, text in units(root, tz).items():
        path = os.path.join(systemd_dir, name)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    for argv in (["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", f"{UNIT}.timer"]):
        rc, out = run(argv)
        if rc != 0:
            raise RuntimeError(f"{' '.join(argv)} failed (exit {rc})")


def disable(run, systemd_dir: str = SYSTEMD) -> None:
    run(["systemctl", "disable", "--now", f"{UNIT}.timer"])
    for name in (f"{UNIT}.service", f"{UNIT}.timer"):
        try:
            os.unlink(os.path.join(systemd_dir, name))
        except FileNotFoundError:
            pass
    run(["systemctl", "daemon-reload"])


def enabled(run) -> bool:
    rc, _ = run(["systemctl", "is-enabled", "--quiet", f"{UNIT}.timer"])
    return rc == 0


def latest_setup_url(repo: str = REPO, channel: str = "stable", get_json=None) -> str:
    if channel != "upstream":
        return f"https://github.com/{repo}/releases/latest/download/setup.sh"
    releases = (get_json or _get_json)(f"https://api.github.com/repos/{repo}/releases?per_page=30")
    tags = [r["tag_name"] for r in releases if isinstance(r, dict) and not r.get("draft")
            and re.fullmatch(r"v\d+\.\d+\.\d+", str(r.get("tag_name", "")))
            and any(a.get("name") == "setup.sh" for a in r.get("assets") or [] if isinstance(a, dict))]
    if not tags:
        raise ValueError("no release with setup.sh")
    newest = max(tags, key=lambda t: tuple(int(x) for x in t[1:].split(".")))
    return f"https://github.com/{repo}/releases/download/{newest}/setup.sh"


def _get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "suslik-auto-update", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read(4 << 20))


def channel(root: str) -> str:
    """stable or upstream (UPDATE_CHANNEL in config/instance.env); anything else is stable."""
    return "upstream" if _env(os.path.join(root, "config", "instance.env")).get("UPDATE_CHANNEL") == "upstream" else "stable"


def real_download(url: str, path: str) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "suslik-auto-update"})
    with urllib.request.urlopen(req, timeout=120) as r, open(path, "wb") as f:
        f.write(r.read(4 << 20))


def backup_running(root: str) -> bool:
    """Is the nightly (or a manual) backup under way? (scripts/backup_page.py reads the same.)"""
    sys.path.insert(0, os.path.join(root, "scripts"))
    try:
        import backup_page
    except ImportError:
        return False
    settings = _env(os.path.join(root, "config", "instance.env"))
    state = os.path.join(settings.get("DATA_DIR") or os.path.join(root, "data"), "home", ".local", "state", "suslik")
    st, _ = backup_page.read_status(os.path.join(state, backup_page.STATUS))
    return backup_page.running_since(st, state, None) is not None


def update_once(root: str, run, download=real_download, clock=time.time, private: str = PRIVATE,
                sleep=time.sleep, busy=backup_running) -> dict:
    """Fetch the newest release's setup.sh and run its `update`. Returns (and keeps) the result."""
    release_install(root)
    before = _version(root)
    os.makedirs(private, mode=0o700, exist_ok=True)
    started = int(clock())
    result = {"started": started, "from": before}
    while busy(root):
        if clock() - started >= BACKUP_WAIT:
            result.update(outcome="waiting", reason="a backup was still running; trying again tomorrow night")
            return _keep(result, private)
        sleep(BACKUP_POLL)
    fd, script = tempfile.mkstemp(dir=private, prefix="auto-update.", suffix=".sh")
    os.close(fd)
    try:
        try:
            download(latest_setup_url(channel=channel(root)), script)
        except (urllib.error.URLError, OSError, ValueError) as e:
            result.update(outcome="failed", reason=f"could not download the newest release ({type(e).__name__})")
            return _keep(result, private)
        rc, out = run(["sh", script, "update"])
        after = _version(root)
        result.update(to=after, exit=rc, finished=int(clock()),
                      outcome="updated" if rc == 0 and after != before else "current" if rc == 0 else "failed")
        if rc != 0:
            lines = [line for line in (out or "").splitlines() if line.strip()]
            result["reason"] = (lines[-1] if lines else f"exit {rc}")[:300]
        return _keep(result, private)
    finally:
        try:
            os.unlink(script)
        except FileNotFoundError:
            pass


def _version(root: str) -> str:
    try:
        with open(os.path.join(root, "VERSION"), encoding="utf-8") as f:
            return f.readline().strip()
    except OSError:
        return ""


def _env(path: str) -> dict[str, str]:
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line.rstrip("\n"))
                if m:
                    out[m.group(1)] = m.group(2).strip().strip('"')
    except OSError:
        pass
    return out


def _keep(result: dict, private: str) -> dict:
    path = os.path.join(private, "auto-update.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(result, f)
    os.replace(tmp, path)
    return result


def _run(argv: list[str]) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=3 * 3600)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, type(e).__name__


def main(argv: list[str], run=_run) -> int:
    cmd = argv[0] if argv else ""
    try:
        if cmd == "enable":
            tz = argv[argv.index("--tz") + 1] if "--tz" in argv[:-1] else ""
            enable(ROOT, tz, run)
            print("Automatic updates are on: every night at 05:45" + (f" ({tz})" if tz else "") + ".")
            return 0
        if cmd == "disable":
            disable(run)
            print("Automatic updates are off.")
            return 0
        if cmd == "status":
            print("Automatic updates are " + ("on" if enabled(run) else "off") + ".")
            try:
                with open(STATUS, encoding="utf-8") as f:
                    last = json.load(f)
                print(f"Last run: {last.get('outcome')} ({last.get('from')} -> {last.get('to', last.get('from'))})"
                      + (f": {last['reason']}" if last.get("reason") else ""))
            except (OSError, ValueError):
                pass
            return 0
        if cmd == "run":
            result = update_once(ROOT, run)
            print(json.dumps(result))
            return 1 if result["outcome"] == "failed" else 0
    except NotHere as e:
        print(f"auto_update: {e}", file=sys.stderr)
        return 3
    print(__doc__.split("\n\n")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
