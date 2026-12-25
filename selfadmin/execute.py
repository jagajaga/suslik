# SPDX-License-Identifier: AGPL-3.0-only
"""What each verb does on the host. Every command line here is a fixed list of words with at
most a validated name in it; nothing from a request is ever handed to a shell.

A state-changing verb follows one shape: check, snapshot what undo needs, apply, check health,
roll back by itself when the check fails. It returns (message, data, undo) where `undo` is the
snapshot stored for `selfadmin undo <request-id>`.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time

from . import approval, store, verbs
from .redact import cap

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
LOG_CAP = 6000
# The answer when the host cannot tell whether a payment, order or booking went through.
PAYMENT_UNCERTAIN = (
    "This payment, order or booking may have gone through, or may still go through, even if its status says "
    "\"failed\" or \"refused\". Tell the owner, who can ask the shop or bank about it. Not finding it doesn't "
    "prove that it won't go through later.")
POLICY_DEFAULTS = {"expiry_minutes": "30", "max_pending": "5", "changes_per_hour": "12", "always_allow": "on"}


class Refused(Exception):
    """The request is well-formed but will not be done; the message is for the assistant."""


class Host:
    """The side effects, in one place so tests replace them."""

    def run(self, argv: list[str], timeout: int = 60, cwd: str | None = None) -> tuple[int, str]:
        env = None
        if argv[0] == "git" and argv[1:3] != ["-C", store.ROOT]:
            # The live repository can be read-only here, with new objects sent elsewhere by these two. A copy keeps
            # its objects itself: there they were lost with the container's /tmp, and the proposal with them.
            env = {k: v for k, v in os.environ.items() if k not in ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")}
        try:
            p = subprocess.run(argv, cwd=cwd or store.ROOT, capture_output=True, text=True, env=env,
                               errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired:
            return 124, f"{argv[0]}: timed out after {timeout}s"
        except OSError:
            return 127, f"{argv[0]}: cannot be started"

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


# ----------------------------------------------------------------------------- the installation

def layout() -> str:
    return "hardened" if store.cfg("STACK_LAYOUT", "legacy") == "hardened" else "legacy"


def project() -> str:
    return store.cfg("COMPOSE_PROJECT_NAME", "mybot")


def container(service: str) -> str:
    return f"{project()}-{service}-1"


def base_state() -> str:
    return os.path.dirname(store.state_dir())


def manifest():
    sys.path.insert(0, os.path.join(store.ROOT, "scripts"))
    import jobs
    return jobs


def modules_on() -> set[str]:
    return set(store.settings.get_list("MODULES"))


def runnable_jobs() -> dict:
    """Jobs the assistant may start: switched on, not a host-only job (the backup), and with a
    way to start them on this layout."""
    m = manifest()
    jobs = m.load(os.path.join(store.ROOT, "config", "jobs.toml"))
    on = modules_on() | set(m.ALWAYS_ON)
    out = {}
    for name, job in jobs.items():
        if job.module not in on or job.runner == "host":
            continue
        if layout() == "legacy" and not job.systemd:
            continue
        out[name] = job
    return out


def skills() -> list[str]:
    d = os.path.join(store.ROOT, "openclaw", "skills")
    try:
        return sorted(n for n in os.listdir(d) if os.path.isfile(os.path.join(d, n, "SKILL.md"))
                      and re.fullmatch(verbs.NAME, n) and n != "self-admin")
    except OSError:
        return []


def secret_keys() -> list[str]:
    """Names of secrets the panel has a field for. Google refresh tokens are not typed: they
    come from signing in (google.relink)."""
    keys = set(store.load_json(os.path.join(os.path.dirname(store.panel_dir()), "schema.json"), {}))
    try:
        with open(os.path.join(store.ROOT, "secrets.template.env"), encoding="utf-8") as f:
            keys |= set(re.findall(r"^#?\s?([A-Z][A-Z0-9_]*)=", f.read(), re.M))
    except OSError:
        pass
    return sorted(k for k in keys if not k.startswith("GOOGLE_REFRESH_TOKEN_"))


def module_services(host: Host | None = None) -> list[str]:
    """The services of the owner's own modules and of the extensions that run here (their compose labels): the
    assistant may ask to restart one that stopped answering (scripts/liveness.py restarts them by itself too)."""
    fmt = '{{.Label "com.docker.compose.service"}}\t{{.Label "suslik.owner-module"}}\t{{.Label "suslik.extension"}}\t' \
          '{{.Label "com.docker.compose.oneoff"}}'
    rc, out = (host or Host()).run(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={project()}",
                                    "--format", fmt], timeout=20)
    found = set()
    for line in out.splitlines() if rc == 0 else []:
        parts = line.split("\t")
        if len(parts) == 4 and parts[3] != "True" and (parts[1] or parts[2]) and re.fullmatch(verbs.NAME, parts[0]):
            found.add(parts[0])
    return sorted(found - set(verbs.SERVICES_RESTARTABLE))


def _note_restart(service: str) -> None:
    """Tell the liveness job (scripts/liveness.py) that this service was restarted on request: it forgets its failures."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("suslik_liveness", os.path.join(store.ROOT, "scripts", "liveness.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.note(service, "assistant")
    except Exception:  # noqa: BLE001 - the restart itself is done; its record is a courtesy
        pass


def context(host: Host | None = None, verb: str = "") -> dict:
    """The lists a request's names are checked against. For a restart, `host` asks Docker for the services of the
    owner's modules and the extensions (no other verb asks Docker anything here)."""
    services = [s for s in verbs.SERVICES_RESTARTABLE if s != "google-actions" or layout() == "hardened"]
    if verb == "restart":
        services += module_services(host)
    from . import modcare
    owner_modules = modcare.modules(host) if verb in modcare.VERBS_OF_MODULES and verb != "module.update" else []
    try:
        labels = list(store.settings.get_map("GMAIL_ACCOUNTS"))
    except ValueError:
        labels = []
    return {"jobs": sorted(runnable_jobs()), "services": services, "modules": list(verbs.MODULES_SWITCHABLE),
            "skills": skills(), "settings": sorted(verbs.SETTINGS), "policy_keys": sorted(verbs.POLICY),
            "update_components": list(verbs.UPDATE_COMPONENTS), "google_labels": labels,
            "secret_keys": secret_keys(), "owner_modules": owner_modules}


def panel_url() -> str:
    explicit = store.cfg("SECRETS_PANEL_URL")
    if explicit:
        return explicit.rstrip("/")
    if layout() == "hardened" and store.cfg("AUTH_MODE", "local") != "domain":
        return f"http://127.0.0.1:{store.cfg('EDGE_HTTP_PORT', '8080')}/secure/secrets"
    return f"https://{store.cfg('DOMAIN', 'localhost')}/secure/secrets"


def policy() -> dict:
    return {**POLICY_DEFAULTS, **store.load_json(store.spath("policy.json"), {})}


# ----------------------------------------------------------------------------- read-only verbs

def _containers(host: Host) -> list[dict]:
    """The project's long-running containers. A one-off run (`run --rm`: a feeder, a job, link-people's graph-tools)
    is left out: it inherits its image's healthcheck, so a run that works can read "unhealthy", and it ends anyway."""
    rc, out = host.run(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={project()}",
                        "--format", "{{.Names}}\t{{.State}}\t{{.Status}}\t{{.Image}}\t"
                                    '{{.Label "com.docker.compose.oneoff"}}'], timeout=30)
    rows = []
    if rc == 0:
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) in (4, 5) and parts[4:] != ["True"]:
                rows.append({"name": parts[0], "state": parts[1], "status": parts[2], "image": parts[3]})
    return rows


def stack_problems(host: Host) -> set[str]:
    return {r["name"] for r in _containers(host) if r["state"] != "running" or "unhealthy" in r["status"]}


def _job_states(host: Host) -> dict:
    jobs = runnable_jobs()
    out: dict = {}
    if layout() == "legacy":
        units = [f"{j.systemd}.service" for j in jobs.values()]
        by_unit = {f"{j.systemd}.service": n for n, j in jobs.items()}
        if not units:
            return out
        rc, text = host.run(["systemctl", "--user", "show", *units, "-p", "Id", "-p", "Result",
                             "-p", "ActiveState", "-p", "ExecMainStartTimestamp"], timeout=30)
        for block in text.split("\n\n"):
            props = dict(ln.split("=", 1) for ln in block.splitlines() if "=" in ln)
            name = by_unit.get(props.get("Id", ""))
            if name:
                out[name] = {"last_result": props.get("Result", "?"), "state": props.get("ActiveState", "?"),
                             "last_start": props.get("ExecMainStartTimestamp", "")}
        return out
    for name in jobs:
        st = store.load_json(os.path.join(base_state(), "scheduler", f"{name}.json"), {})
        out[name] = {k: v for k, v in st.items() if isinstance(v, (str, int, float, bool))}
    return out


def _iso(ts) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts))) if ts else ""
    except (TypeError, ValueError):
        return ""


def v_status(ops, args):
    host = ops.host
    rc, head = host.run(["git", "-C", store.ROOT, "log", "-1", "--format=%h %s"], timeout=15)
    disks = {}
    for label, path in (("checkout", store.ROOT), ("vault", store.cfg("VAULT_HOST_DIR"))):
        if path and os.path.isdir(path):
            u = shutil.disk_usage(path)
            disks[label] = {"used_pct": round(100 * u.used / u.total, 1), "free_gb": round(u.free / 2**30, 1)}
    mem = None
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            m = re.search(r"^MemAvailable:\s+(\d+) kB", f.read(), re.M)
            mem = round(int(m.group(1)) / 2**20, 1) if m else None
    except OSError:
        pass
    updates = store.load_json(os.path.join(base_state(), "update-status.json"), {})
    versions = {name: c.get("running") for name, c in (updates.get("components") or {}).items()
                if isinstance(c, dict)}
    return "", {"layout": layout(), "containers": _containers(host), "jobs": _job_states(host),
                "code": head.strip() if rc == 0 else "?", "versions": versions, "disk": disks,
                "memory_available_gb": mem, "modules": sorted(modules_on()),
                "self_admin": {"approval": approval.mode(), "enrolled": approval.enrolled(),
                               "grants": len(approval.grants())}}, None


def v_health(ops, args):
    path = os.path.join(base_state(), "health-state.json")
    st = store.load_json(path, {})
    try:
        checked = _iso(os.path.getmtime(path))
    except OSError:
        checked = ""
    now = ops.now()
    problems = [{"key": k, "severity": p.get("severity"), "message": p.get("msg"), "since": _iso(p.get("first")),
                 "silenced": (st.get("silenced") or {}).get(k, 0) > now}
                for k, p in sorted((st.get("problems") or {}).items()) if isinstance(p, dict)]
    return ("no problems at the last check" if not problems else f"{len(problems)} problem(s)"), \
        {"checked_at": checked, "problems": problems,
         "hint": "explain <key> says what a problem means and what can be done about it"}, None


def v_logs(ops, args):
    target, lines = args["target"], int(args.get("lines", 120))
    since = args.get("since", "1h")
    jobs = runnable_jobs()
    if target in jobs:
        if layout() == "legacy":
            unit = {"m": "min", "h": "h", "d": "d"}[since[-1]]
            rc, out = ops.host.run(["journalctl", "--user", "-u", f"{jobs[target].systemd}.service", "--since",
                                    f"-{since[:-1]}{unit}", "-n", str(lines), "--no-pager", "-o", "cat"], timeout=40)
        else:
            path = os.path.join(base_state(), "scheduler", "logs", f"{target}.log")
            try:
                with open(path, "rb") as f:
                    f.seek(max(0, os.path.getsize(path) - 200_000))
                    out = "\n".join(f.read().decode("utf-8", "replace").splitlines()[-lines:])
                rc = 0
            except OSError:
                rc, out = 1, "no log for this job yet"
    else:
        name = container(target)
        if name not in {r["name"] for r in _containers(ops.host)}:
            raise Refused(f"{target} is neither a job nor a service of this stack")
        rc, out = ops.host.run(["docker", "logs", "--since", since, "--tail", str(lines), name], timeout=40)
    text = cap(ops.redactor.text(ANSI.sub("", out)), LOG_CAP)
    return "", {"target": target, "since": since, "exit": rc, "log": text,
                "note": "redacted and size-capped; addresses, tokens and keys are replaced"}, None


def _secrets_applied() -> dict:
    """KEY -> time of the last panel apply that named it (the panel's audit log has names only)."""
    out: dict = {}
    try:
        with open(os.path.join(os.path.dirname(store.panel_dir()), "audit.log"), encoding="utf-8") as f:
            for line in f.readlines()[-400:]:
                parts = line.rstrip("\n").split("\t")
                if len(parts) >= 4 and parts[1] == "host" and parts[2] in ("applied", "oauth_linked"):
                    names = parts[3].split(",") if parts[2] == "applied" else \
                        ["GOOGLE_REFRESH_TOKEN_" + parts[3].split(" ")[0].upper()]
                    for key in names:
                        if re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
                            out[key] = _iso(parts[0])
    except OSError:
        pass
    return out


def v_config(ops, args):
    status = store.load_json(os.path.join(os.path.dirname(store.panel_dir()), "status.json"), {})
    set_keys = sorted(k for k, v in status.items() if isinstance(v, dict) and v.get("set"))
    return "", {"settings": dict(store.settings.load()), "secret_keys_set": set_keys,
                "secret_keys_unset": sorted(set(secret_keys()) - set(set_keys)),
                "secrets_last_applied": _secrets_applied(),
                "settings_i_may_change": {k: v[1] for k, v in verbs.SETTINGS.items()},
                "policy": policy(),
                "note": "secret values are never shown, to anyone, by any verb"}, None


def v_updates(ops, args):
    from . import selfupdate
    st = store.load_json(os.path.join(base_state(), "update-status.json"), {})
    comps = {}
    for name, c in (st.get("components") or {}).items():
        if isinstance(c, dict):
            comps[name] = {"running": c.get("running"), "latest": c.get("latest"), "behind": bool(c.get("behind")),
                           "security": bool(c.get("security_releases") or c.get("advisories")),
                           "i_can_apply": name in verbs.UPDATE_COMPONENTS and (updates_on() or selfupdate.switched_on())}
    os_ = st.get("os") or {}
    return "", {"checked_at": _iso(st.get("checked_at")), "components": comps,
                "os": {k: os_.get(k) for k in ("security_pending", "reboot_required_days", "auto_security_updates")},
                "summary": st.get("weekly_line") or "everything is current",
                "self_update": {"last_or_running": selfupdate.public_status(ops.now()),
                                "how": "OpenClaw (myself): `openclaw.update` when the owner asks in chat, no approval "
                                       "step; `openclaw.update.status` checks upstream now and links the release notes"},
                "note": "this is the last daily check; the other components are upgraded by a human following docs/UPDATES.md"}, None


def v_backup(ops, args):
    st = store.load_json(os.path.join(base_state(), "backup-status.json"), {})
    now = ops.now()
    out = {k: st.get(k) for k in ("last_backup_result", "last_restore_result", "consecutive_failures")}
    for k in ("last_backup_ok", "last_backup_failed", "last_restore_ok", "last_mirror_ok"):
        if st.get(k):
            out[k] = _iso(st[k])
            out[k + "_hours_ago"] = round((now - float(st[k])) / 3600, 1)
    return ("no backup status on this installation" if not st else ""), out, None


EXPLAIN = [
    ("gtoken:", "A Google refresh token expired or was revoked. Fix: google.relink <label>; the owner links it "
                "again in the app (Settings ▸ Connections ▸ Google). If the OAuth client itself was replaced, first secret.request "
                "GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET, then relink every account.", "docs/modules/google.md"),
    ("unit:", "The last run of that job failed. Read `logs <job>`, then `job.run <job>` once the cause is clear.", "docs/HEALTH.md"),
    ("stale:", "A job has not run within its limit. `status` shows its timer; `job.run <job>` starts it.", "docs/HEALTH.md"),
    ("container:", "A service is missing, stopped, unhealthy or restarting. Read `logs <service>`; `restart <service>` if it is in my list.", "docs/HEALTH.md"),
    ("mcp:", "A graph tool server does not answer. Usually the graph database (memgraph) or the server itself: `logs graph-tools`, `restart graph-tools`.", "docs/HEALTH.md"),
    ("fresh:", "An import has not produced new data in time. Find its job in `status`, read its log.", "docs/HEALTH.md"),
    ("backup:", "The nightly backup or its restore test has a problem. I can show `backup.status`; fixing it is for a human.", "docs/BACKUP.md"),
    ("disk:", "A disk is nearly full. I cannot delete data; tell the owner what is large.", "docs/HEALTH.md"),
    ("memory", "Little memory is available. `status` shows containers; a restart of a leaking service may help.", "docs/HEALTH.md"),
    ("update:", "Software is behind or has a published advisory. `updates` lists it. OpenClaw itself I update with "
                "`openclaw.update` when the owner asks in chat; the other components are upgraded by a human.", "docs/UPDATES.md"),
    ("meetings:", "The meetings importer failed or is stuck. `logs meetings-incremental`.", "docs/HEALTH.md"),
    ("telegram:", "The Telegram history run did not finish cleanly. Its log is on the host; a human looks.", "docs/HEALTH.md"),
    ("scheduler:", "The scheduler container is not running jobs. A human restarts it.", "docs/HEALTH.md"),
    ("google:oauth-client", "The Google OAuth client was replaced or deleted. Fix: secret.request GOOGLE_OAUTH_CLIENT_ID, "
                            "secret.request GOOGLE_OAUTH_CLIENT_SECRET (the owner sets both in the app), then google.relink "
                            "for every account. Never OAuth Playground, never values in chat.", "docs/modules/google.md"),
    ("selfadmin", "Self-administration: what I may ask for, how approvals work, the kill switch.", "docs/SELF_ADMIN.md"),
]


def v_explain(ops, args):
    key = args["key"]
    for prefix, text, doc in EXPLAIN:
        if key.startswith(prefix):
            return text, {"key": key, "doc": doc}, None
    return "I have no note for this key; docs/HEALTH.md lists every check.", {"key": key, "doc": "docs/HEALTH.md"}, None


def v_grants(ops, args):
    return "", {"grants": [{"id": g["id"], "kind": g["kind"], "since": _iso(g.get("created")), "uses": g.get("uses", 0)}
                           for g in approval.grants()],
                "note": "the owner revokes one in the panel, with `selfadmin revoke <id>` on the host, "
                        "or by telling me: grant.revoke"}, None


def v_pending(ops, args):
    return "", {"pending": [{"id": r["id"], "verb": r["verb"], "args": r["args"], "expires": _iso(r.get("expires"))}
                            for r in store.records() if r.get("state") == "pending"]}, None


def v_audit(ops, args):
    return "", {"lines": store.audit_tail(25)}, None


# ----------------------------------------------------------------------------- safe verbs

def v_lock(ops, args):
    store.save_json(store.spath("locked.json"), {"at": int(ops.now()), "by": "assistant"})
    return ("Locked. Every request is refused until the owner unlocks in the panel or runs "
            "`scripts/selfadmin unlock` on the host. I cannot unlock myself."), {}, None


def locked() -> bool:
    return os.path.exists(store.spath("locked.json"))


def v_grant_revoke(ops, args):
    if not approval.revoke_grant(args["id"]):
        raise Refused("no such grant")
    return "revoked", {}, None


def v_cancel(ops, args):
    rec = store.load_record(args["id"])
    if not rec or rec.get("state") != "pending":
        raise Refused("no waiting request with this id")
    ops.finish(rec, "cancelled", False, "cancelled by the assistant")
    return "cancelled", {}, None


# ----------------------------------------------------------------------------- link verbs

# The owner gives a key or signs in to Google in the Suslik app, never on the server's web panel (the owner's rule:
# "must be done through apps"). These verbs answer with the app page's link and a ready card whose button opens it;
# the assistant shows the card in his chat. The host also tells him in one message where to go, without a link to
# the panel.
DONE_OPTION = dict(id="done", label="Done")     # the card's one answer


def _app_card(title: str, text: str, label: str, link: str) -> dict:
    """A suslik_card (suslik/src/cards.js): a link button to the app page and a Done answer (a card can't be only
    links), so the assistant hears back and checks again."""
    return {"kind": "buttons", "title": title, "text": text,
            "options": [{"id": "open", "label": label, "style": "primary", "url": link}, DONE_OPTION]}


def v_google_relink(ops, args):
    label = args["label"]
    link = "suslik://settings/google-setup"
    sent = ops.notify(f"🔗 Google account \"{label}\" needs to be linked again. In the Suslik app: Settings ▸ "
                      "Connections ▸ Google ▸ Link it again.", [])
    card = _app_card(f"Link the Google account \"{label}\" again?",
                     "In the app: Settings ▸ Connections ▸ Google ▸ Link it again. Then tap Done.", "Open Google", link)
    return ("Show the owner `card` with suslik_card: its button opens Settings ▸ Connections ▸ Google in the app, "
            "where he links the account again. Allow about 3 minutes after Done, then check `health`."), \
        {"link": link, "card": card, "sent_to_owner": sent}, None


def v_secret_request(ops, args):
    key = args["key"]
    link = "suslik://settings/secrets-key-" + key
    sent = ops.notify(f"🔑 A new value is needed for {key}. Set it in the Suslik app: Settings ▸ Secrets ▸ {key}. "
                      "Never in chat.", [])
    card = _app_card(f"Set {key} in the app?", f"Settings ▸ Secrets ▸ {key}. The value never goes through the chat. "
                     "Then tap Done.", "Open the key", link)
    return ("Show the owner `card` with suslik_card: its button opens that key's page in the app, where he types the "
            "value. I never see it. `config.show` tells whether the key is set and when it was last applied."), \
        {"link": link, "card": card, "sent_to_owner": sent, "key": key}, None


# ----------------------------------------------------------------------------- settings file

def _env_quote(value: str) -> str:
    return f'"{value}"' if re.search(r"[\s#,=]", value) else value


def write_setting(key: str, value: str | None) -> str | None:
    """Set (or with None remove) one key of the settings file, keeping every other line.
    Returns the previous value, None when the key was absent."""
    path = str(store.settings.env_path())
    with open(path, encoding="utf-8") as f:
        text = f.read()
    old = store.settings.parse(text, path).get(key)
    out, done = [], False
    for line in text.split("\n"):
        if re.match(rf"^{re.escape(key)}=", line):
            if value is not None and not done:
                out.append(f"{key}={_env_quote(value)}")
            done = True
        else:
            out.append(line)
    if not done and value is not None:
        if out and out[-1] == "":
            out.pop()
        out += [f"{key}={_env_quote(value)}", ""]
    new = "\n".join(out)
    if store.settings.parse(new, path).get(key) != value:
        raise Refused("the settings file would not read back as intended; nothing was changed")
    tmp = f"{path}.selfadmin.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, os.stat(path).st_mode & 0o777)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(new)
    os.replace(tmp, path)
    store.settings.reload()
    return old


def _settings_healthy(host: Host) -> bool:
    rc, _ = host.run([sys.executable, os.path.join(store.ROOT, "config", "instance_settings.py"), "check"], timeout=20)
    return rc == 0


def v_setting_set(ops, args):
    key, value = args["key"], args["value"]
    old = write_setting(key, value)
    if not _settings_healthy(ops.host):
        write_setting(key, old)
        raise Refused("the settings file failed its check after the change; the old value is back")
    return f"{key} is set; it takes effect at the next run of what reads it", \
        {"key": key, "previous": old}, {"kind": "setting", "key": key, "old": old}


def _set_list_member(key: str, name: str, present: bool) -> str | None:
    current = store.settings.load().get(key)
    items = [i.strip() for i in (current or "").split(",") if i.strip()]
    if (name in items) == present:
        return current
    new = [i for i in items if i != name] + ([name] if present else [])
    return write_setting(key, ",".join(new))


# ----------------------------------------------------------------------------- low-risk verbs

def v_job_run(ops, args):
    name = args["name"]
    job = runnable_jobs().get(name)
    if not job:
        raise Refused("this job is not available now")
    host = ops.host
    if layout() == "hardened":
        rc, out = host.run(["docker", "exec", "-d", container("scheduler"), "python3",
                            "stack/scheduler/scheduler.py", "--once", name], timeout=60)
        if rc != 0:
            raise Refused("the scheduler did not accept the job")
        return f"{name} was started in the scheduler; `status` shows its result", {"job": name}, {"kind": "none"}
    unit = f"{job.systemd}.service"
    rc, out = host.run(["systemctl", "--user", "start", "--no-block", unit], timeout=30)
    if rc != 0:
        raise Refused(f"systemd did not start {unit}")
    state, result = "?", "?"
    for _ in range(20):
        host.sleep(2)
        rc, out = host.run(["systemctl", "--user", "show", unit, "-p", "ActiveState", "-p", "Result"], timeout=15)
        props = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
        state, result = props.get("ActiveState", "?"), props.get("Result", "?")
        if state not in ("activating", "active", "reloading"):
            break
    if state in ("activating", "active", "reloading"):
        return f"{name} is still running; `status` and `logs {name}` show how it ends", {"job": name, "state": state}, {"kind": "none"}
    if result != "success":
        raise Refused(f"{name} ran and failed (result: {result}); read `logs {name}`")
    return f"{name} ran and succeeded", {"job": name, "result": result}, {"kind": "none"}


def _wait_running(host: Host, name: str, limit_s: int = 300) -> bool:
    waited = 0
    while waited <= limit_s:
        rc, out = host.run(["docker", "inspect", "-f",
                            "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}", name], timeout=15)
        words = out.split()
        if rc == 0 and words[:1] == ["running"] and (len(words) == 1 or words[1] == "healthy"):
            return True
        host.sleep(5)
        waited += 5
    return False


def v_restart(ops, args):
    name = container(args["service"])
    if name not in {r["name"] for r in _containers(ops.host)}:
        raise Refused("this service does not run on this installation")
    rc, out = ops.host.run(["docker", "restart", "-t", "20", name], timeout=180)
    if rc != 0:
        raise Refused("docker did not restart the service")
    if not _wait_running(ops.host, name):
        raise Refused(f"{args['service']} was restarted but did not become healthy in 5 minutes; "
                      f"read `logs {args['service']}` and tell the owner")
    if args["service"] not in verbs.SERVICES_RESTARTABLE:
        _note_restart(args["service"])
    return f"{args['service']} was restarted and is healthy", {"service": args["service"]}, {"kind": "none"}


def _timers(module: str) -> list[str]:
    m = manifest()
    jobs = m.load(os.path.join(store.ROOT, "config", "jobs.toml"))
    return sorted(f"{j.systemd}.timer" for j in jobs.values() if j.module == module and j.systemd)


def _timer_states(host: Host, timers: list[str]) -> dict[str, bool]:
    out = {}
    for t in timers:
        rc, text = host.run(["systemctl", "--user", "is-enabled", t], timeout=15)
        out[t] = text.strip() == "enabled"
    return out


def _apply_module(host: Host, timers: dict[str, bool]) -> bool:
    ok = True
    for t, enabled in timers.items():
        rc, _ = host.run(["systemctl", "--user", "enable" if enabled else "disable", "--now", t], timeout=30)
        ok = ok and rc == 0
    return ok


def v_module_set(ops, args):
    name, on = args["name"], args["state"] == "on"
    host = ops.host
    undo = {"kind": "module", "name": name, "modules": store.settings.load().get("MODULES")}
    if layout() == "legacy":
        timers = _timers(name)
        before = _timer_states(host, timers)
        undo["timers"] = before
        if undo["modules"] is not None:     # a host without the key runs every module's checks
            _set_list_member("MODULES", name, on)
        want = {t: on for t in timers}
        if not _apply_module(host, want) or _timer_states(host, timers) != want or not _settings_healthy(host):
            undo_module(ops, undo)
            raise Refused(f"could not switch the timers of {name}; everything is as it was")
        return f"module {name} is {args['state']} ({len(timers)} timer(s))", {"timers": timers}, undo
    _set_list_member("MODULES", name, on)
    note = ""
    if on:
        rc, _ = host.run(["docker", "exec", container("scheduler"), "scripts/stack", "up", "-d", "--no-build"], timeout=600)
        if rc != 0:
            undo_module(ops, undo)
            raise Refused(f"the stack did not start the services of {name}; MODULES is as it was")
    else:
        note = " Its containers keep running until a human runs `scripts/stack up -d --remove-orphans`."
    host.run(["docker", "restart", container("scheduler")], timeout=120)
    return f"module {name} is {args['state']}; the scheduler was restarted to follow it.{note}", {}, undo


def undo_module(ops, undo: dict) -> None:
    write_setting("MODULES", undo.get("modules"))
    if undo.get("timers"):
        _apply_module(ops.host, undo["timers"])
    elif layout() == "hardened":
        ops.host.run(["docker", "restart", container("scheduler")], timeout=120)


def _skill_path(name: str) -> str:
    return f"skills.entries.{name}.enabled"


def _gateway_config(host: Host, *words: str) -> tuple[int, str]:
    return host.run(["docker", "exec", container("openclaw-gateway"), "node", "dist/index.js", "config", *words],
                    timeout=90)


def _skill_state(host: Host, name: str) -> str:
    rc, out = _gateway_config(host, "get", _skill_path(name))
    last = (out.strip().splitlines() or [""])[-1].strip()
    return last if rc == 0 and last in ("true", "false") else "unset"


def _skill_write(host: Host, name: str, value: str) -> bool:
    if value == "unset":
        rc, _ = _gateway_config(host, "unset", _skill_path(name))
    else:
        rc, _ = _gateway_config(host, "set", _skill_path(name), value, "--strict-json")
    return rc == 0


def v_skill_set(ops, args):
    name, want = args["name"], "true" if args["state"] == "on" else "false"
    before = _skill_state(ops.host, name)
    undo = {"kind": "skill", "name": name, "old": before}
    if not _skill_write(ops.host, name, want) or _skill_state(ops.host, name) != want:
        _skill_write(ops.host, name, before)
        raise Refused("the gateway did not accept the change; the skill is as it was")
    if layout() == "hardened":      # the settings are what a later render copies into the gateway
        undo["lists"] = {k: store.settings.load().get(k) for k in ("BOT_SKILLS", "BOT_SKILLS_OFF")}
        _set_list_member("BOT_SKILLS", name, want == "true")
        _set_list_member("BOT_SKILLS_OFF", name, want == "false")
    return f"skill {name} is {args['state']}; new conversations see the change", {"previous": before}, undo


def v_policy_set(ops, args):
    cur = store.load_json(store.spath("policy.json"), {})
    old = cur.get(args["key"])
    cur[args["key"]] = args["value"]
    store.save_json(store.spath("policy.json"), cur)
    return f"policy {args['key']} is now {args['value']}", {"previous": old or POLICY_DEFAULTS[args["key"]]}, \
        {"kind": "policy", "key": args["key"], "old": old}


# ----------------------------------------------------------------------------- updates

def updates_on() -> bool:
    return store.cfg("SELFADMIN_UPDATES", "off") == "on"


def precheck_update(args) -> tuple[str, dict]:
    component, version = args["component"], args["version"]
    if not updates_on():
        raise Refused("upgrades through me are switched off on this installation (SELFADMIN_UPDATES); "
                      "a human follows docs/UPDATES.md")
    known = (store.load_json(os.path.join(base_state(), "update-status.json"), {}).get("components") or {}).get(component) or {}
    if not known.get("behind") or known.get("latest") != version:
        raise Refused("the update check does not list this version as the next one for this component; "
                      "I only apply the version `updates` shows")
    script = os.path.join(store.ROOT, "scripts", "updates", f"{component}.sh")
    if not os.path.isfile(script):
        raise Refused("there is no automated procedure for this component; a human follows docs/UPDATES.md")
    return script, known


def v_update_apply(ops, args):
    component, version = args["component"], args["version"]
    script, known = precheck_update(args)
    host = ops.host
    before = stack_problems(host)
    rc, out = host.run([script, "backup", version], timeout=1800)
    if rc != 0:
        raise Refused("the pre-upgrade backup failed, so nothing was changed")
    undo = {"kind": "update", "component": component, "version": version, "from": known.get("running")}
    rc, out = host.run([script, "apply", version], timeout=3600)
    ok = rc == 0
    if ok:
        rc, out = host.run([script, "verify", version], timeout=900)
        ok = rc == 0 and stack_problems(host) <= before
    if not ok:
        rb, _ = host.run([script, "rollback", version], timeout=3600)
        tail = cap(ops.redactor.text(ANSI.sub("", out)), 1200)
        raise Refused(f"the upgrade of {component} failed its checks and was rolled back "
                      f"({'rollback succeeded' if rb == 0 else 'ROLLBACK FAILED - tell the owner now'}). Last output:\n{tail}")
    return f"{component} is now {version}; the previous version is kept for undo", {"from": known.get("running")}, undo


# ----------------------------------------------------------------------------- undo

def v_undo(ops, args):
    return do_undo(ops, args["id"])


def do_undo(ops, rid: str):
    path = store.spath("undo", f"{rid}.json")
    undo = store.load_json(path, None)
    if not undo:
        raise Refused("there is nothing recorded to undo for this request")
    if undo.get("undone"):
        raise Refused("this change was already undone")
    kind = undo.get("kind")
    if kind == "none":
        raise Refused("this kind of action has no undo (a job run or a restart leaves nothing to restore)")
    if kind == "setting":
        write_setting(undo["key"], undo.get("old"))
    elif kind == "module":
        undo_module(ops, undo)
    elif kind == "skill":
        if not _skill_write(ops.host, undo["name"], undo.get("old", "unset")):
            raise Refused("the gateway did not accept the old value")
        for key, old in (undo.get("lists") or {}).items():
            write_setting(key, old)
    elif kind == "policy":
        cur = store.load_json(store.spath("policy.json"), {})
        if undo.get("old") is None:
            cur.pop(undo["key"], None)
        else:
            cur[undo["key"]] = undo["old"]
        store.save_json(store.spath("policy.json"), cur)
    elif kind == "update":
        script = os.path.join(store.ROOT, "scripts", "updates", f"{undo['component']}.sh")
        rc, _ = ops.host.run([script, "rollback", undo["version"]], timeout=3600)
        if rc != 0:
            raise Refused("the rollback script failed; a human must look")
    elif kind == "code":
        from . import codeprop
        codeprop.revert(ops, undo)
    elif kind == "module-care":
        from . import modcare
        modcare.undo(ops, undo)
    else:
        raise Refused("unknown undo record")
    undo["undone"] = int(ops.now())
    store.save_json(path, undo)
    return f"undone: {kind} change of request {rid}", {"kind": kind}, {"kind": "none"}


def table() -> dict:
    from . import codeprop, logins, modcare, payments, selfupdate
    return {**logins.TABLE, **payments.TABLE, **selfupdate.TABLE, **modcare.TABLE,
        "status": v_status, "health": v_health, "logs": v_logs, "config.show": v_config, "updates": v_updates,
        "backup.status": v_backup, "explain": v_explain, "grants": v_grants, "pending": v_pending, "audit": v_audit,
        "lock": v_lock, "grant.revoke": v_grant_revoke, "cancel": v_cancel,
        "google.relink": v_google_relink, "secret.request": v_secret_request,
        "code.propose": codeprop.v_propose, "code.apply": codeprop.v_apply,
        "job.run": v_job_run, "restart": v_restart, "module.set": v_module_set, "skill.set": v_skill_set,
        "setting.set": v_setting_set, "undo": v_undo, "update.apply": v_update_apply, "policy.set": v_policy_set,
    }
