#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Copies of the backup: the owner's own add-ons (docs/modules/backup.md "Copies of your backup").

A copy is a record "copy my backups to <place>", made by the assistant when he asks for one or by him in the apps. It
does nothing until he signs in to the place in the app and turns it on with a signed request. Every night, after the
backup, each copy that is on gets the backup's encrypted repository: a byte mirror behind the mirror guard
(scripts/backup.py check_mirror), so a copy opens with the same backup key.

What is kept, all in DATA_DIR/backups/config (the backup leaves that folder out; the assistant never mounts it):
    copies.json            the records: no secret
    copies/<id>.conf       the copy's sign-in: one rclone remote section named [<id>], mode 600

    backup_copies.py list                   the records, one line each (no account, no secret)
    backup_copies.py adopt [--dry-run]      turn BACKUP_MIRROR (config/instance.env) into a copy, same place and files
    backup_copies.py unadopt <id>           undo adopt: BACKUP_MIRROR back, the copy's record and sign-in removed

Stdlib only.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time

VERSION = 1
MAX_COPIES = 4
RECORDS = "copies.json"
CONF_DIR = "copies"
CLOUD_DIR = "signin"            # the mailboxes of the add-ons' sign-ins (scripts/cloud_signin.py)
STATES = ("new", "on", "paused")
MADE_BY = ("assistant", "app", "adopted")
# A folder inside the place: up to three names of letters, digits, spaces and _ . - (no "..", no leading dot).
FOLDER_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9 _-][A-Za-z0-9 _.-]{0,63}(/[A-Za-z0-9 _-][A-Za-z0-9 _.-]{0,63}){0,2}$")
DEFAULT_FOLDER = "Suslik backup copy"
ID_RE = re.compile(r"^my-copy-[a-z]+(-[2-9])?$")
SECTION_RE = re.compile(r"^\[([^\]\n]+)\][ \t]*$")
# What each kind is (C3). backend: the rclone backend; signin: "rclone" (rclone's own OAuth, finished by the device),
# or None (nothing to sign in to); scope: extra `rclone authorize` flags.
KINDS = {
    "dropbox": {"title": "Dropbox", "backend": "dropbox", "signin": "rclone", "flags": []},
    "drive": {"title": "Google Drive", "backend": "drive", "signin": "rclone", "flags": ["--drive-scope", "drive.file"]},
    "folder": {"title": "A folder on this server", "backend": "local", "signin": None, "flags": []},
}
OFFERED = ("dropbox", "drive")   # what "Add a copy" and the assistant may make; "folder" and "rclone" only by adopt
ADOPTED_TITLES = {"dropbox": "Dropbox", "drive": "Google Drive", "onedrive": "OneDrive", "box": "Box",
                  "pcloud": "pCloud", "s3": "S3 storage", "b2": "Backblaze B2", "sftp": "SFTP server",
                  "webdav": "WebDAV", "local": "A folder on this server"}


class Refused(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# ── where things are ─────────────────────────────────────────────────────────────────────────────
def config_dir(data_dir: str) -> str:
    return os.path.join(data_dir, "backups", "config")


def records_path(data_dir: str) -> str:
    return os.path.join(config_dir(data_dir), RECORDS)


def conf_path(data_dir: str, cid: str) -> str:
    if not ID_RE.match(cid):
        raise Refused("bad_id", "No such copy")
    return os.path.join(config_dir(data_dir), CONF_DIR, f"{cid}.conf")


def folder_root(data_dir: str) -> str:
    """Where a `folder` copy may be: under DATA_DIR/backups/copies (mount another disk there). The backup container
    may write under DATA_DIR/backups only."""
    return os.path.join(data_dir, "backups", "copies")


def _write_private(path: str, text: str) -> None:
    """Atomically, mode 600 from the start (never readable by others, not even for a moment). Run as root (adopt from
    ./install), the file and a folder it makes go to the owner of the folder above, as everything the backup writes
    (scripts/backup.py own): the services run as the installation's user."""
    parent = os.path.dirname(path)
    if not os.path.isdir(parent):
        os.makedirs(parent, mode=0o700, exist_ok=True)
        _own_like(parent, os.path.dirname(parent))
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        _own_like(tmp, parent)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _own_like(path: str, like: str) -> None:
    if os.getuid() == 0:
        st = os.stat(like)
        os.chown(path, st.st_uid, st.st_gid)


def sha(text: str | None) -> str:
    return hashlib.sha256((text or "").encode()).hexdigest()


# ── the records ──────────────────────────────────────────────────────────────────────────────────
def load(data_dir: str) -> dict:
    """{version, copies: [record]}. A missing file is no copies; an unreadable one raises (never "no copies": a run
    must not take that as "nothing to do" silently; the caller says it could not tell)."""
    try:
        with open(records_path(data_dir), encoding="utf-8") as f:
            v = json.load(f)
    except FileNotFoundError:
        return {"version": VERSION, "copies": []}
    if not isinstance(v, dict) or not isinstance(v.get("copies"), list):
        raise ValueError("copies.json is not a list of copies")
    v["copies"] = [c for c in v["copies"] if isinstance(c, dict) and ID_RE.match(str(c.get("id", "")))]
    return v


def save(data_dir: str, v: dict) -> None:
    _write_private(records_path(data_dir), json.dumps(v, indent=1, sort_keys=True) + "\n")


def find(v: dict, cid: str) -> dict | None:
    return next((c for c in v["copies"] if c.get("id") == cid), None)


def new_id(kind: str, taken: set[str]) -> str:
    base = f"my-copy-{kind}"
    for n in ("", "-2", "-3", "-4", "-5", "-6", "-7", "-8", "-9"):
        if base + n not in taken:
            return base + n
    raise Refused("too_many", f"You have {MAX_COPIES} copies already. Remove one first.")


def check_folder(kind: str, folder) -> str:
    folder = DEFAULT_FOLDER if folder in (None, "") else folder
    if not isinstance(folder, str) or not FOLDER_RE.match(folder) or folder != folder.strip():
        raise Refused("bad_folder", "A folder name has letters, digits, spaces and _ . - (up to three levels, "
                      "separated by /).")
    return folder


def signin_script(repo_dir: str) -> str:
    """The sign-in's script in the checkout (stack/backup/copy-signin.sh), which the backup container mounts read-only."""
    return os.path.join(repo_dir, "stack", "backup", "copy-signin.sh")


def is_local(rec: dict) -> bool:
    return rec["kind"] == "folder" or rec.get("backend") == "local"


def target(rec: dict, data_dir: str, repo_id: str | None) -> str:
    """What rclone copies to. An adopted copy: exactly the place BACKUP_MIRROR named. A copy made here: a subfolder
    named after the main repository's id, so after "Change where backups go" a new copy starts beside the old one
    instead of being refused as another backup forever (design B4). None when the id is not known."""
    if rec.get("adoptedFrom"):
        return rec["folder"] if is_local(rec) else f"{rec['id']}:{rec['folder']}"
    if not repo_id or not re.fullmatch(r"[0-9a-f]{12,64}", repo_id):
        raise ValueError("the backup's repository id is not known")
    sub = f"{rec['folder']}/{repo_id[:12]}"
    return os.path.join(folder_root(data_dir), sub) if is_local(rec) else f"{rec['id']}:{sub}"


def token_print(data_dir: str, cid: str) -> str:
    """A fingerprint of the copy's sign-in (its refresh token, else its whole section): a new sign-in changes it."""
    sec = sections(read_conf(data_dir, cid) or "").get(cid, "")
    m = re.search(r"^token[ \t]*=[ \t]*(\{.*\})[ \t]*$", sec, re.M)
    try:
        tok = json.loads(m.group(1)) if m else None
    except ValueError:
        tok = None
    return sha(tok.get("refresh_token") if isinstance(tok, dict) and tok.get("refresh_token") else sec)


def head(rec: dict, data_dir: str) -> str:
    """What `backup.copy.on` signs: the copy, its folder, the full account address he saw and which sign-in it is
    (first 12 hex of a sha256). Another account or a new sign-in is another head: the old signature is stale."""
    text = "\n".join((rec["id"], rec["kind"], rec["folder"], rec.get("account") or "", token_print(data_dir, rec["id"])))
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def mask(email: str | None) -> str | None:
    """j***@g***.com: enough to tell two accounts apart, not enough to be the address."""
    if not isinstance(email, str) or "@" not in email:
        return None
    user, _, host = email.strip().partition("@")
    parts = host.split(".")
    if not user or len(parts) < 2 or not all(parts):
        return None
    return f"{user[0]}***@{parts[0][0]}***.{parts[-1]}"


# ── rclone sections ──────────────────────────────────────────────────────────────────────────────
def sections(text: str) -> dict[str, str]:
    """{name: the section's text, header line included}, in file order; text before the first header is dropped."""
    out: dict[str, list[str]] = {}
    cur = None
    for line in text.splitlines(keepends=True):
        m = SECTION_RE.match(line.rstrip("\r\n"))
        if m:
            cur = m.group(1).strip()
            out[cur] = [line if line.endswith("\n") else line + "\n"]
        elif cur is not None:
            out[cur].append(line if line.endswith("\n") else line + "\n")
    return {k: "".join(v).rstrip("\n") + "\n" for k, v in out.items()}


def replace_sections(text: str, new: dict[str, str]) -> str:
    """`text` with each named section's lines replaced by `new[name]`; everything else as it was, byte for byte."""
    out, skip = [], False
    for line in text.splitlines(keepends=True):
        m = SECTION_RE.match(line.rstrip("\r\n"))
        if m:
            skip = m.group(1).strip() in new
            if skip:
                out.append(new[m.group(1).strip()].rstrip("\n") + "\n\n")
                continue
        if not skip:
            out.append(line)
    return "".join(out)


def section_type(section: str) -> str | None:
    m = re.search(r"^type[ \t]*=[ \t]*(\S+)[ \t]*$", section, re.M)
    return m.group(1) if m else None


def renamed(section: str, name: str) -> str:
    lines = section.splitlines(keepends=True)
    return f"[{name}]\n" + "".join(lines[1:])


def write_conf(data_dir: str, cid: str, section: str) -> None:
    if not section.startswith(f"[{cid}]\n"):
        raise ValueError("a copy's sign-in is its own section")
    _write_private(conf_path(data_dir, cid), section)


def read_conf(data_dir: str, cid: str) -> str | None:
    try:
        with open(conf_path(data_dir, cid), encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


class RunConf(str):
    """The path of a run config (a str, what rclone gets as RCLONE_CONFIG) and what it was made from."""
    cid: str
    own_sha: str
    main_path: str
    main_sha: str
    main_sections: dict


def run_config(data_dir: str, main_conf: str, cid: str) -> RunConf:
    """The rclone config one copy's run reads: the main config (the backup's own place, the source) plus the copy's
    section, mode 600, beside the copy's own file. rclone writes a refreshed token into the file it reads; writeback
    takes such sections back afterwards, each only into a file that is still what it was here."""
    own = read_conf(data_dir, cid) or ""
    main = _read(main_conf) or ""
    main_sections = sections(main)
    main_sections.pop(cid, None)                 # a main-config section of that name never stands in for the copy's
    text = "".join(s + "\n" for s in main_sections.values()) + own
    path = RunConf(os.path.join(config_dir(data_dir), CONF_DIR, f"{cid}.run.conf"))
    path.cid, path.own_sha, path.main_path, path.main_sha = cid, sha(own), main_conf, sha(main)
    path.main_sections = main_sections
    _write_private(path, text)
    return path


def writeback(data_dir: str, run: RunConf) -> list[str]:
    """After the run (design H1/H2): the copy's section as rclone left it goes back into the copy's own file, and a
    changed section of the main config into rclone.conf, each only when that file is still byte for byte what the run
    started from (a new sign-in, a Remove or another writer since wins; a missing file is never made again). The run
    config is removed. Returns the files written ("copy", "main")."""
    cid = run.cid
    text = _read(run)
    try:
        os.unlink(run)
    except FileNotFoundError:
        pass
    if text is None:
        return []
    after = sections(text)
    wrote = []
    own_now = read_conf(data_dir, cid)
    mine = after.get(cid)
    if (own_now is not None and sha(own_now) == run.own_sha and mine and section_type(mine)
            and sections(own_now).get(cid) != mine):
        write_conf(data_dir, cid, mine)
        wrote.append("copy")
    changed = {k: v for k, v in after.items() if k != cid and k in run.main_sections and run.main_sections[k] != v
               and section_type(v)}
    main_now = _read(run.main_path)
    if changed and main_now is not None and sha(main_now) == run.main_sha:
        _write_private(run.main_path, replace_sections(main_now, changed))
        wrote.append("main")
    return wrote


# ── adopting BACKUP_MIRROR (the migration) ───────────────────────────────────────────────────────
def plan_adopt(settings: dict, data_dir: str) -> dict:
    """What adopt would do, or Refused with the reason. Changes nothing."""
    mirror = (settings.get("BACKUP_MIRROR") or "").strip()
    if settings.get("STACK_LAYOUT") != "hardened":
        raise Refused("not_enabled", "Copies need the standard layout (STACK_LAYOUT=hardened); BACKUP_MIRROR keeps "
                      "working as it is.")
    if not mirror:
        raise Refused("nothing", "BACKUP_MIRROR is not set: there is nothing to adopt.")
    v = load(data_dir)
    if any(c.get("adoptedFrom") for c in v["copies"]):
        raise Refused("done", "A BACKUP_MIRROR was adopted already. Undo that first (unadopt), then adopt again.")
    if len(v["copies"]) >= MAX_COPIES:
        raise Refused("too_many", f"There are {MAX_COPIES} copies already. Remove one first.")
    taken = {c["id"] for c in v["copies"]}
    if mirror.startswith("/") or ":" not in mirror.split("/", 1)[0]:
        path = os.path.normpath(mirror)
        if not path.startswith(os.path.join(data_dir, "backups") + "/"):
            raise Refused("outside", f"BACKUP_MIRROR is a folder outside {os.path.join(data_dir, 'backups')}, which the "
                          "backup container can't reach. Nothing was adopted.")
        return {"id": new_id("folder", taken), "kind": "folder", "backend": "local", "folder": path,
                "section": None, "mirror": mirror}
    remote, _, path = mirror.partition(":")
    try:
        with open(os.path.join(config_dir(data_dir), "rclone.conf"), encoding="utf-8") as f:
            found = sections(f.read()).get(remote)
    except FileNotFoundError:
        found = None
    if not found or not section_type(found):
        raise Refused("no_remote", "BACKUP_MIRROR names an rclone remote that the backup's rclone.conf doesn't have. "
                      "Nothing was adopted.")
    backend = section_type(found)
    kind = backend if backend in ("dropbox", "drive") else "rclone"
    cid = new_id(kind, taken)
    return {"id": cid, "kind": kind, "backend": backend, "folder": path.rstrip("/"), "section": renamed(found, cid),
            "mirror": mirror}


def adopt(settings: dict, data_dir: str, set_settings, backup_env, status_path: str | None,
          now: float | None = None) -> dict:
    """BACKUP_MIRROR becomes a copy that is on: same remote (its section copied, renamed), same folder, same files.
    `backup_env()` copies config/instance.env aside first; `set_settings` clears BACKUP_MIRROR last, so a failure
    before leaves the mirror as it was (and a copy that equals it is never run twice: backup.py skips BACKUP_MIRROR
    while a copy adopted from that value exists)."""
    p = plan_adopt(settings, data_dir)
    now = int(now if now is not None else time.time())
    if p["section"] is not None:
        write_conf(data_dir, p["id"], p["section"])
    v = load(data_dir)
    title = KINDS[p["kind"]]["title"] if p["kind"] in KINDS else ADOPTED_TITLES.get(p["backend"], p["backend"])
    rec = {"id": p["id"], "kind": p["kind"], "backend": p["backend"], "folder": p["folder"], "title": title,
           "madeBy": "adopted", "note": "", "createdAt": now, "state": "on", "account": None, "everOn": True,
           "adoptedFrom": p["mirror"]}
    v["copies"].append(rec)
    save(data_dir, v)
    if status_path:
        _carry_status(status_path, p["id"])
        if p["kind"] in OFFERED:        # listed among his add-ons, as if he had asked for it (other kinds: Backups page)
            write_addon(os.path.dirname(status_path), rec, data_dir)
    backup_env()
    set_settings({"BACKUP_MIRROR": ""})
    return rec


def _carry_status(status_path: str, cid: str) -> None:
    """The mirror's last result becomes the copy's, so the page shows the last night at once."""
    try:
        with open(status_path, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return
    if not isinstance(st, dict):
        return
    def epoch(v):            # the status keeps time.time() floats; a copy's times are whole seconds
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    run = {"state": st.get("mirror_state"), "lastOk": epoch(st.get("last_mirror_ok"))}
    if st.get("last_mirror_ok") or st.get("mirror_state"):
        failed = bool(st.get("mirror_error"))
        at = epoch(st.get("last_backup_ok")) or epoch(st.get("last_mirror_ok"))
        run["lastRun"] = {"at": at, "ok": not failed}
        if failed:
            run["error"] = str(st.get("mirror_error"))[-600:]
    st.setdefault("copies", {})[cid] = {k: v for k, v in run.items() if v is not None}
    tmp = status_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1, sort_keys=True)
    os.replace(tmp, status_path)


def _uncarry_status(status_path: str, cid: str) -> None:
    try:
        with open(status_path, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return
    run = (st.get("copies") or {}).pop(cid, None) if isinstance(st, dict) and isinstance(st.get("copies"), dict) else None
    if not isinstance(run, dict):
        return
    for src, dst in (("state", "mirror_state"), ("lastOk", "last_mirror_ok"), ("error", "mirror_error")):
        if run.get(src) is not None:
            st[dst] = run[src]
    tmp = status_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1, sort_keys=True)
    os.replace(tmp, status_path)


def unadopt(settings: dict, data_dir: str, cid: str, set_settings, status_path: str | None = None) -> str:
    """Undo adopt: BACKUP_MIRROR back to the value it had, the copy's record and its section removed, its last result
    back as the mirror's (so the page shows it at once)."""
    v = load(data_dir)
    rec = find(v, cid)
    if not rec or not rec.get("adoptedFrom"):
        raise Refused("unknown", "No adopted copy of that id.")
    if (settings.get("BACKUP_MIRROR") or "").strip() not in ("", rec["adoptedFrom"]):
        raise Refused("conflict", "BACKUP_MIRROR names another place now; nothing was changed.")
    set_settings({"BACKUP_MIRROR": rec["adoptedFrom"]})
    if status_path:
        _uncarry_status(status_path, cid)
        import shutil
        shutil.rmtree(os.path.join(os.path.dirname(status_path), "connectors", cid), ignore_errors=True)
    v["copies"] = [c for c in v["copies"] if c["id"] != cid]
    save(data_dir, v)
    try:
        os.unlink(conf_path(data_dir, cid))
    except FileNotFoundError:
        pass
    return rec["adoptedFrom"]


# ── the backup-copy recipe's hooks (scripts/addon_recipes.py; docs/modules/connectors.md "Recipes") ─────────────
# A copy is an add-on of his: a `my-copy-<kind>[-n]` description with `"addon": {"recipe": "backup-copy", ...}`,
# proposed by the assistant (skill addons) or by him in the app, approved on the add-on sheet (signed). Approving
# makes the record below (state new); its sign-in and the signed backup.copy.on are the recipe's setup step.
def _where() -> tuple[str, str]:
    """(DATA_DIR, the state directory) of this installation, as the connector service sees them."""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config"))
    import instance_settings  # noqa: E402
    data = instance_settings.get("DATA_DIR")
    if not data:
        raise Refused("not_enabled", "DATA_DIR is not set.")
    return data, os.environ.get("MYBOT_STATE_DIR") or os.path.join(data, "home", ".local", "state", "suslik")


def make_record(cid: str, kind: str, folder=None, made_by: str = "assistant", data_dir: str | None = None,
                now: float | None = None) -> dict:
    """After his signed approval of the add-on: the copy's record, off (`new`) until its own setup turns it on. An
    update of the add-on (same id) leaves a record that is there as it is."""
    data_dir = data_dir or _where()[0]
    if not ID_RE.match(str(cid)) or not cid.startswith(f"my-copy-{kind}"):
        raise Refused("bad_id", "A copy's add-on is named my-copy-<kind>.")
    if kind not in OFFERED:
        raise Refused("bad_kind", "Suslik can copy your backups to Dropbox or Google Drive.")
    folder = check_folder(kind, folder)
    v = load(data_dir)
    old = find(v, cid)
    if old is not None:
        return old
    if len(v["copies"]) >= MAX_COPIES:
        raise Refused("too_many", f"You have {MAX_COPIES} copies already. Remove one first.")
    rec = {"id": cid, "kind": kind, "folder": folder, "title": KINDS[kind]["title"],
           "madeBy": "assistant" if made_by == "assistant" else "app", "note": "",
           "createdAt": int(now if now is not None else time.time()), "state": "new", "account": None, "everOn": False}
    v["copies"].append(rec)
    save(data_dir, v)
    return rec


def addon_view(cid: str, data_dir: str | None = None, state_dir: str | None = None) -> dict | None:
    """What the add-on's row shows (merged into its `addon` block): the last copy in his words, what is left to set
    up, and the row's own state and sentence (`rowState`, `rowDetail`)."""
    if data_dir is None or state_dir is None:
        data_dir, state_dir = _where()
    rec = find(load(data_dir), cid)
    if rec is None:
        return {"setup": "This copy is not set up on the server. Remove it and add it again.",
                "rowState": "failed", "rowDetail": "Not set up on the server."}
    try:
        with open(os.path.join(state_dir, "backup-status.json"), encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    run = (st.get("copies") or {}).get(cid) if isinstance(st, dict) and isinstance(st.get("copies"), dict) else None
    run = run if isinstance(run, dict) else {}
    last = run.get("lastRun") if isinstance(run.get("lastRun"), dict) else None
    title = rec.get("title") or rec["kind"]
    out: dict = {"lastRun": None, "nextRun": None}
    if last and isinstance(last.get("at"), int):
        ok = bool(last.get("ok"))
        out["lastRun"] = {"at": last["at"], "ok": ok,
                          "did": f"Copied the backup to {title}." if ok else "",
                          "why": "" if ok else str(run.get("why") or "The copy didn't finish.")[:300]}
    if isinstance(run.get("lastOk"), int):
        out["lastOk"] = run["lastOk"]
    signed_in = KINDS.get(rec["kind"], {}).get("signin") is None or read_conf(data_dir, cid) is not None
    if rec["state"] == "new":
        check = rec.get("check") if isinstance(rec.get("check"), dict) else {}
        if not signed_in:
            out["setup"] = f"Finish setting up: sign in to {title}."
        elif check.get("verdict") in ("new", "ok") and check.get("head") == head(rec, data_dir):
            out["setup"] = "Finish setting up: turn the copy on."
        elif check.get("verdict"):
            out["setup"] = str(check.get("why") or "This place can't take the copy.")[:300]
        else:
            out["setup"] = f"Checking {title}."
        out["rowState"], out["rowDetail"] = "waiting", out["setup"]
    elif rec["state"] == "paused":
        out["rowState"], out["rowDetail"] = "off", "Paused."
    elif out["lastRun"] and not out["lastRun"]["ok"]:
        out["rowState"], out["rowDetail"] = "failed", out["lastRun"]["why"]
    else:
        out["rowState"] = "connected"
        out["rowDetail"] = out["lastRun"]["did"] if out["lastRun"] else "On: the first copy runs after the next backup."
    return out


def pause(cid: str, data_dir: str | None = None) -> None:
    """His pause of the add-on: no copy is made until he resumes it (on the copy's own setup, from paused only)."""
    data_dir = data_dir or _where()[0]
    v = load(data_dir)
    rec = find(v, cid)
    if rec is not None and rec["state"] == "on":
        rec["state"] = "paused"
        save(data_dir, v)


def remove_record(cid: str, data_dir: str | None = None) -> None:
    """His removal of the add-on (signed connector.delete): the record and its sign-in go; what is in the place stays."""
    data_dir = data_dir or _where()[0]
    v = load(data_dir)
    if find(v, cid) is None:
        return
    v["copies"] = [c for c in v["copies"] if c["id"] != cid]
    save(data_dir, v)
    for path in (conf_path(data_dir, cid),):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


def definition_for(rec: dict) -> dict:
    """The add-on's description of a copy (what adopt writes; what the skill proposes looks the same)."""
    title = rec.get("title") or rec["kind"]
    return {"id": rec["id"], "version": 1, "title": f"Copy of my backups in {title}",
            "blurb": f"Copies the encrypted backup to {title} after every nightly backup.",
            "addon": {"recipe": "backup-copy", "with": {"kind": rec["kind"], "folder": rec["folder"]},
                      "schedule": {"after": "backup"}, "outputs": [{"backupCopy": {}}]}}


def write_addon(state_dir: str, rec: dict, like: str) -> None:
    """connectors/<id>/definition.json and its on mark, as an approved add-on has them (adopt)."""
    base = os.path.join(state_dir, "connectors", rec["id"])
    _write_private(os.path.join(base, "definition.json"), json.dumps(definition_for(rec), indent=1) + "\n")
    _write_private(os.path.join(base, "on"), "")
    _own_like(base, like)


# ── command line (on the host, as the installation's user) ───────────────────────────────────────
def _main(argv: list[str]) -> int:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, os.path.join(root, "config"))
    sys.path.insert(0, os.path.join(root, "scripts"))
    import instance_settings  # noqa: E402
    settings = instance_settings.load()
    data_dir = settings.get("DATA_DIR", "")
    if not data_dir:
        print("DATA_DIR is not set in config/instance.env")
        return 2
    cmd = argv[0] if argv else ""
    try:
        if cmd == "list" and len(argv) == 1:
            for c in load(data_dir)["copies"]:
                print(f"{c['id']}  {c['state']}  {c.get('title', '')}  made by {c.get('madeBy')}")
            return 0
        if cmd == "adopt" and argv[1:] in ([], ["--dry-run"]):
            if argv[1:] == ["--dry-run"]:
                p = plan_adopt(settings, data_dir)
                depth = len([s for s in p["folder"].split("/") if s])
                print(f"would make {p['id']} (kind {p['kind']}, rclone type {p['backend']}), on, folder of "
                      f"{depth} level(s), its sign-in copied from rclone.conf; then clear BACKUP_MIRROR "
                      "(config/instance.env copied aside first)")
                return 0
            import installer  # noqa: E402  (the one writer of config/instance.env)
            env = os.path.join(root, "config", "instance.env")

            def backup_env() -> None:
                with open(env, encoding="utf-8") as f:
                    text = f.read()
                _write_private(f"{env}.pre-adopt-{int(time.time())}", text)

            state = os.environ.get("MYBOT_STATE_DIR") or os.path.join(data_dir, "home", ".local", "state", "suslik")
            rec = adopt(settings, data_dir, installer.set_settings, backup_env, os.path.join(state, "backup-status.json"))
            print(f"adopted: {rec['id']} is on; BACKUP_MIRROR cleared (undo: backup_copies.py unadopt {rec['id']})")
            return 0
        if cmd == "unadopt" and len(argv) == 2:
            import installer  # noqa: E402
            state = os.environ.get("MYBOT_STATE_DIR") or os.path.join(data_dir, "home", ".local", "state", "suslik")
            unadopt(settings, data_dir, argv[1], installer.set_settings, os.path.join(state, "backup-status.json"))
            print("BACKUP_MIRROR is back; the copy was removed (its files stay where they are)")
            return 0
    except Refused as e:
        print(str(e))
        return 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
