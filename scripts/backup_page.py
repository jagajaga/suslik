# SPDX-License-Identifier: AGPL-3.0-only
"""The Backups page in the apps (docs/modules/backup.md "The Backups page"): the summary fields beyond #74's proof
(scripts/extension_api.py ExtensionApi.backup), Back up now, and the backup key's export and confirmation. The
connector service (scripts/connector.py) routes the actions; the gateway has checked the owner, and for the key his
device's signature (suslik/src/secrets.js). Stdlib only.

What no answer holds: a path, a remote's address, rclone's or restic's own text, or the key, except the export's
own `key` field, which nothing here logs or keeps."""
from __future__ import annotations

import errno
import json
import os
import threading
import time
from typing import Callable, Mapping

import backup_dest
import backup_key
import connectors_registry as registry

Refused = registry.Refused
STATUS = "backup-status.json"
MANUAL = "backup-manual.json"           # when Back up now last started a run (the rate limit), beside the status
MANUAL_EVERY_S = 3600                   # one manual start an hour
JOB = "bot-backup"                      # the nightly job (config/jobs.toml): its scheduler state says it is running
MIRROR_STATES = ("ok", "new", "refused", "unchecked")
_lock = threading.Lock()                # one check-and-start at a time in this service


def hardened(settings: Mapping[str, str]) -> bool:
    return settings.get("STACK_LAYOUT") == "hardened"


def read_status(path: str | None) -> tuple[dict, bool]:
    """(backup-status.json, unreadable). A missing file is no backup yet ({}, False); one that exists and cannot be
    read or is not an object is ({}, True): the page then says it can't tell, never that there are no backups."""
    if not path:
        return {}, False
    try:
        with open(path, "rb") as f:
            v = json.loads(f.read(1 << 20))
    except FileNotFoundError:
        return {}, False
    except (OSError, ValueError):
        return {}, True
    return (v, False) if isinstance(v, dict) else ({}, True)


def _num(v) -> int | None:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _job_state(state_dir: str | None) -> dict:
    if not state_dir:
        return {}
    try:
        with open(os.path.join(state_dir, "scheduler", f"{JOB}.json"), encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def running_since(st: dict, state_dir: str | None, manual_since: float | None) -> int | None:
    """Since when a backup is under way: the run's own mark (running_since: the upload), the nightly job's scheduler
    state (also its restore test), or a manual start this service made and has not seen end. Never the run's lock."""
    since = _num(st.get("running_since"))
    if since is not None:
        return since
    job = _job_state(state_dir)
    if job.get("running") is True:
        return _num(job.get("last_start")) or 0
    return _num(manual_since)


def restore(st: dict) -> dict | None:
    """{at, ok} of the last restore test, or None when none is recorded. A failed test with no time is {None, False}."""
    result = st.get("last_restore_result")
    if result not in ("ok", "failed"):
        return None
    test = st.get("last_restore_test") if isinstance(st.get("last_restore_test"), dict) else {}
    at = _num(test.get("at"))
    if at is None and result == "ok":
        at = _num(st.get("last_restore_ok"))
    return {"at": at, "ok": result == "ok"}


def mirror(st: dict, settings: Mapping[str, str]) -> dict | None:
    """None when no second copy is set (BACKUP_MIRROR); else its state as the last run found it (null: no run has
    checked it yet), when it last synced, and whether the last sync failed. Never rclone's text or the place."""
    if not settings.get("BACKUP_MIRROR"):
        return None
    state = st.get("mirror_state") if st.get("mirror_state") in MIRROR_STATES else None
    return {"state": state, "lastOk": _num(st.get("last_mirror_ok")),
            "lastFailed": state in ("ok", "new") and bool(st.get("mirror_error"))}


def _manual(state_dir: str | None) -> dict:
    try:
        with open(os.path.join(state_dir or "", MANUAL), encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def next_manual_at(state_dir: str | None) -> int | None:
    last = _num(_manual(state_dir).get("lastStart"))
    return last + MANUAL_EVERY_S if last is not None and time.time() < last + MANUAL_EVERY_S else None


def summary(st: dict, settings: Mapping[str, str], state_dir: str | None, manual_since: float | None) -> dict:
    """The page's fields beyond ExtensionApi.backup()'s own."""
    path = backup_key.password_file(settings)
    key_problem = backup_key.problem(path) if hardened(settings) else "not_here"
    confirmed = backup_key.confirmed_at(path) if key_problem is None else None
    return {
        "restore": restore(st),
        "mirror": mirror(st, settings),
        "running": {"since": since} if (since := running_since(st, state_dir, manual_since)) is not None else None,
        "canBackUpNow": hardened(settings) and bool(settings.get("BACKUP_REMOTE")),
        "backUpNowAfter": next_manual_at(state_dir),
        "canConfirmKey": key_problem is None,
        "keyProblem": None if key_problem in (None, "not_here") else key_problem,
        "keyConfirmed": confirmed is not None,
        "keyConfirmedAt": confirmed,
        "destination": backup_dest.describe(settings),
        "canChangeDestination": hardened(settings) and bool(state_dir),
    }


def _write_manual(state_dir: str, value: dict | None) -> None:
    path = os.path.join(state_dir, MANUAL)
    if value is None:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def back_up_now(settings: Mapping[str, str], state_dir: str | None, start: Callable[[], None] | None,
                manual_since: float | None, log: Callable[[str], None]) -> dict:
    """Start the backup-only run (scripts/backup.py run --manual) in the background: {started, since}. 409 not_set_up
    or running, 429 too_soon (one start an hour, spent only by a start), 501 on the old layout."""
    if not hardened(settings) or start is None or not state_dir:
        raise Refused(501, "not_enabled", "Back up now isn't available on this server; it backs up every night.")
    if not settings.get("BACKUP_REMOTE"):
        raise Refused(409, "not_set_up", "Backups aren't set up on this server yet.")
    with _lock:
        st, _ = read_status(os.path.join(state_dir, STATUS))
        if running_since(st, state_dir, manual_since) is not None:
            raise Refused(409, "running", "A backup is running now. The result shows here when it's done.")
        now = time.time()
        if (after := next_manual_at(state_dir)) is not None:
            raise Refused(429, "too_soon", "A backup was started less than an hour ago. Try again later.",
                          retryAfterSec=max(1, int(after - now)))
        before = _manual(state_dir) or None
        _write_manual(state_dir, {"lastStart": int(now)})
        try:
            start()
        except Exception:
            _write_manual(state_dir, before)       # nothing started: the hour is not spent
            raise
    log("backup: a backup-only run was started from the app")
    return {"started": True, "since": int(now)}


def _of_the_key(act: Callable, log: Callable[[str], None]):
    """`act`'s answer, or a fixed refusal. Nothing of an error is passed on or logged, as its text could hold the key."""
    try:
        return act()
    except backup_key.NotText:
        why = (409, "not_text", "The backup key isn't one line of plain characters, so the apps can't show it.")
    except FileNotFoundError:
        why = (409, "no_key", "There is no backup key on this server yet.")
    except backup_key.Spent:
        why = (409, "replayed", "This request was used already. Confirm a new one.")
    except backup_key.NotRecorded:
        why = (409, "not_recorded", "The server couldn't record that this request was used, so the key wasn't shown.")
    except OSError as e:
        why = (409, "unreadable", "The backup key can't be read on the server just now.") \
            if e.errno in (errno.EACCES, errno.EPERM, errno.ELOOP, errno.EISDIR) or str(e) == "not a file" \
            else (500, "failed", "The backup key couldn't be handled just now.")
    except Exception as e:  # noqa: BLE001 - only its class is logged
        log(f"backup: the key could not be handled ({type(e).__name__})")
        why = (500, "failed", "The backup key couldn't be handled just now.")
    raise Refused(*why)


def export_key(settings: Mapping[str, str], request, log: Callable[[str], None]) -> dict:
    """The key for one signed request (its id, used up before the file is read): {key, groups}. Only the gateway
    calls this, after the owner's signature was checked; it gives the answer to the signing device only."""
    path = backup_key.password_file(settings)
    if path is None:
        raise Refused(501, "not_enabled", "The backup key is kept on the server's command line on this server.")
    if not isinstance(request, str) or not backup_key.REQUEST.fullmatch(request):
        raise Refused(400, "bad_request", "No signed request.")
    text, synced = _of_the_key(lambda: backup_key.export(path, request), log)
    log("backup: the key was shown to the device that asked" + ("" if synced else
        " (its record could not be synced on this filesystem; a power cut could let the same request show it again)"))
    return {"key": text, "groups": backup_key.groups(text)}


def confirm_key(settings: Mapping[str, str], typed, log: Callable[[str], None]) -> dict:
    """Record that the owner has the key, when the groups he typed are right: {confirmed, at}. 400 wrong_group."""
    path = backup_key.password_file(settings)
    if path is None:
        raise Refused(501, "not_enabled", "The backup key is kept on the server's command line on this server.")
    now = int(time.time())
    if not _of_the_key(lambda: backup_key.confirm(path, typed, now), log):
        raise Refused(400, "wrong_group", "Those groups don't match the backup key. Check your copy and try again.")
    log("backup: the owner confirmed the backup key")
    return {"confirmed": True, "at": now}


def change_destination(settings: Mapping[str, str], state_dir: str | None, body,
                       start: Callable[[str, str | None], None] | None,
                       manual_since: float | None, log: Callable[[str], None], *, check=None,
                       now: Callable[[], float] = time.time) -> dict:
    """"Change where backups go" (the signed change backup.destination; the gateway checked the owner's signature and
    the secret key's hash). Checks the bucket from this server (scripts/backup_dest.py: made when none is named, no
    other backup in it, a test object written, read back, deleted and gone) before anything changes; then writes the
    remote and starts (`start(remote, media)`, in the background) the backup module, the repository with the same
    backup key, and a full first run there. Backups already made stay where they were. The encrypted media store (chat
    photos and files) moves to the bucket too while it holds nothing yet (`media`: its MEDIA_STORE_REMOTE, else None):
    files already stored stay where they are, since their links in notes point there. 400 bad_*, 409 running, 422 for a bucket
    that failed the check, 501 on the old layout. Nothing here logs or answers the secret key."""
    if not hardened(settings) or start is None or not state_dir:
        raise Refused(501, "not_enabled", "Where backups go can't be changed from the apps on this server.")
    b = body if isinstance(body, dict) else {}
    values = [b.get(k) if isinstance(b.get(k), str) else "" for k in ("endpoint", "bucket", "accessKey", "secretKey")]
    try:
        dest = backup_dest.parse(*values)
    except backup_dest.Problem as p:
        raise Refused(400, p.code, str(p)) from None
    with _lock:
        st, _ = read_status(os.path.join(state_dir, STATUS))
        if running_since(st, state_dir, manual_since) is not None:
            raise Refused(409, "running", "A backup is running now. Change where backups go when it's done.")
        current = backup_dest.describe(settings) or {}
        same = current.get("kind") == "s3" and current.get("host") == dest.host and current.get("bucket") == dest.bucket
        try:
            dest = (check or backup_dest.check)(dest, allow_repo=same)
        except backup_dest.Problem as p:
            log(f"backup: a new place for backups failed the check ({p.code})")
            raise Refused(422, p.code, str(p)) from None
        remote = backup_dest.write_remote(backup_dest.config_dir(settings), dest, int(now()))
        moved, media_words = backup_dest.write_media_remote(os.path.join(settings.get("DATA_DIR", ""), "media"), dest)
        start(remote, backup_dest.media_place(dest) if moved else None)
    shown = backup_dest.shown_name({"kind": "s3", "provider": dest.provider, "host": dest.host, "bucket": dest.bucket})
    log(f"backup: backups now go to {shown} ({dest.host}); media store {'moved there' if moved else 'kept'}")
    return {"ok": True, "destination": backup_dest.describe({**settings, "BACKUP_REMOTE": remote}),
            "message": f"Backups now go to {shown}. The first backup there has started; this page shows when it's done. "
                       + media_words}


def record_failure(state_dir: str, message: str, now: float | None = None) -> None:
    """A change of place whose first backup could not even start (the module or the repository): the page's last
    backup says so, as a failed nightly run would."""
    path = os.path.join(state_dir, STATUS)
    st, _ = read_status(path)
    st.update(last_backup_result="failed", last_backup_failed=time.time() if now is None else now,
              last_backup_error=message[:300])
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
