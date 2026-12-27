# SPDX-License-Identifier: AGPL-3.0-only
"""Every extension in one shape, and what the apps may do to one (docs: the one extension standard, §4.3, §4.7, §6,
§8.5), for the connector service's /v1/ext routes (scripts/connector.py) and the gateway's /api/v1/connect/ext family
behind them (suslik/src/extensions.js). The shape is tests/fixtures/extensions/api/extension.schema.json, which the
gateway's tests and the apps read too.

Where an extension's on-state and state come from, by its facets and its sign-in kind (never by its id):

  fetch / adapter, and his own   the engine's: MYBOT_STATE_DIR/connectors/<id>/on, its sign-in and its last run, as
                                 connectors_more's row already has them (Registry.view)
  runs / service / legacy.module the registry's switch (Registry.ext_on, set_ext_on): while the MODULES half of a
                                 switch is still running the state is `connecting`, and a PUT answers at once
  keys                           on while one of its keys is set in secrets.env
  token / form (no engine)       on while it has a sign-in: the accounts connectors_more lists (a Slack workspace)

One handler per sign-in kind (HANDLERS, keyed by the schema's $defs.authKind). In step 1 none, keys, token, form and
oauth2 do what today's code does (connectors_more.More, connectors_registry.Registry); an oauth2 owner client
(the guided setup), device-link and embedded-web answer 501 not_enabled until their migration.

Unsigned here (§8.5, step 1): turning an extension off, turning a catalog extension on, memory on or off, starting a
run, and writing the settings an extension itself declares. Turning one of his own (my-*) on stays the signed
connector.on, deleting it the signed connector.delete. A backup change arrives with step 2 (501 until then).

What no answer holds: a secret, a key's value, a path (stores say what they keep and whether it is sealed, never
where), or where a facet runs (D50). Values that come in (a token, a password, a code) go to today's code once and
are never logged here."""
from __future__ import annotations

import dataclasses
import datetime as dt
import inspect
import json
import os
import re
import sys
import time
from typing import Callable
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import action_outcome  # noqa: E402  (the one shape of an action's queued/running/done/failed)
except ImportError:        # a tree mixed with older files (an update half done) lists as before; actions wait for it
    action_outcome = None
import connectors_registry as registry  # noqa: E402
import backup_page  # noqa: E402
import extension_gen  # noqa: E402
import server_proof  # noqa: E402
from connectors.engine import definition  # noqa: E402

Refused = registry.Refused
LABEL_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
CHECK_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
JOB_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
VALUE_MAX = 4096
SETTING_MAX = 500
NEXT_HORIZON_DAYS = 8                   # a cron line fires within a week (jobs.Job.previous_fire looks as far)
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
# A setting's type (connectors/schema.json settings[].type) and what its value must look like; a type not here
# takes one printable line.
TYPE_RE = {"digits": re.compile(r"^[0-9]{1,40}$"), "number": re.compile(r"^-?[0-9]{1,30}(\.[0-9]{1,30})?$"),
           "email": EMAIL_RE, "switch": re.compile(r"^(true|false)$")}
LINE_RE = re.compile(r"^[^\x00-\x1f\x7f]*$")
# The field a sign-in of an extension that takes several accounts asks first: which account this is.
LABEL_FIELD = {"name": "label", "label": "Nickname for this account", "secret": False, "placeholder": "work",
               "pattern": LABEL_RE.pattern, "hint": "a-z, 0-9 and _, starting with a letter"}
# connectors_more's row states that are not the schema's own word for the same thing.
ROW_STATES = {"waiting": "connecting"}
OWN_SWITCH = ("runs", "service")        # facets that make an extension the registry's to switch


class NotYet(Refused):
    """A sign-in kind (or a change) that is designed and not built yet: 501 not_enabled."""

    def __init__(self, what: str):
        super().__init__(501, "not_enabled", f"{what} is not available on this server yet.")


@dataclasses.dataclass
class Context:
    """What the view reads beside the registry, and the effects it may have, all injected: secrets.env (names and
    whether set; values are never answered), instance.env and its writer, connectors_more's More (None: only the
    registry's rows), the MODULES switch in progress (switching(module)), MYBOT_STATE_DIR (the scheduler's job state
    and backup-status.json), the scheduler's one-off run (run_job(name[, count]) -> its outcome) and the outcome of
    the last one asked for (job_run(name)), the keys' labels and the service's log."""
    secrets: Callable[[], dict] = dict
    settings: Callable[[], dict] = dict
    set_settings: Callable[[dict], None] | None = None
    more: object | None = None
    switching: Callable[[str], bool] = lambda module: False
    state_dir: str | None = None
    run_job: Callable[..., dict | None] | None = None
    job_run: Callable[[str], dict | None] = lambda name: None
    key_labels: dict = dataclasses.field(default_factory=dict)
    log: Callable[[str], None] = lambda text: None
    # Back up now (scripts/backup_page.py): starts the backup-only run in the background; None where nothing can
    manual_backup: Callable[[], None] | None = None
    manual_running: Callable[[], float | None] = lambda: None
    # Change where backups go: starts the new place's backup (module, repository, first full run) in the background
    backup_destination: Callable[[str, str | None], None] | None = None
    # the copies of the backup (scripts/copies_page.py): {copies, canAddCopy, copyKinds}, {} where not offered
    copies_summary: Callable[[], dict] = dict
    # an add-on that signs in through rclone (scripts/cloud_signin.py CloudSignin); None where not offered
    cloud: object | None = None


# why a scheduled run did not succeed, by the scheduler's word for it, in the owner's words (the log has the rest)
# What a state that needs him says when nothing more precise is known (it never comes with an empty detail).
EMPTY_DETAIL = {
    "failed": "Its last run did not finish. If it keeps failing, ask the assistant to look at it.",
    "needs_signin": "It was signed out: sign in again.",
}

def _said(v) -> str | None:
    """A run's own `partial:`/`skipped:` sentence as the apps show it: one line, at most 300 characters."""
    v = " ".join(str(v).split())[:300] if isinstance(v, str) else ""
    return v or None


RUN_REASONS = {
    "timeout": "It took too long and was stopped. It tries again at its next scheduled time.",
    "interrupted": "A server update cut it short. It runs again within a few minutes.",
    "failed": "It stopped with an error. If it keeps failing, ask the assistant to look at it.",
}


# ── what a description says ────────────────────────────────────────────────────────────────────
def facets(d: dict) -> list[str]:
    return definition.facets(registry.bare(d))


def engine(d: dict) -> bool:
    """The engine fetches it in the sandbox (fetch or adapter), or it is his own."""
    return d["place"] == "custom" or registry.runs_in_engine(d)


def own_switch(d: dict) -> bool:
    """The registry switches it (root/<id>/on, and MODULES while it has a legacy.module)."""
    return bool(set(facets(d)) & set(OWN_SWITCH)) or bool((d.get("legacy") or {}).get("module"))


def auths(d: dict) -> list[dict]:
    """Its ways in: its `auth`, or, without one, rclone's own client or its keys (one way each) when it declares any."""
    if d.get("rclone"):
        return [{"kind": "oauth2", "client": "rclone", **d["rclone"]}]
    return d.get("auth") or ([{"kind": "keys"}] if d.get("keys") else [])


def signin_kind(d: dict) -> str:
    """The kind of its first way in; a description without `auth` signs in with its keys, or needs nothing."""
    ways = auths(d)
    return ways[0]["kind"] if ways else "none"


def on_switch(d: dict) -> bool:
    """It has an on-switch: the engine's (root/<id>/on) or the registry's (own_switch, or a kind that needs nothing).
    Without one (a keys or a token kind the engine does not run) it is on while it is usable: a key is set, a sign-in
    is held (_view's `on`)."""
    return engine(d) or own_switch(d) or signin_kind(d) == "none"


def several(d: dict) -> bool:
    """It takes one sign-in for each of several accounts (a Slack workspace each)."""
    return d.get("multiple") is True


def listed(d: dict) -> bool:
    """In extensions[]: the catalog's and his own. An account is in accounts[]; the platform's parts and the
    destinations are not services the owner connects."""
    return d["place"] in ("catalog", "custom") and definition.kind_of(d) != "account"


def addressable(d: dict | None) -> bool:
    return d is not None and d["place"] in ("catalog", "custom")


def _field(f: dict, secret: bool | None = None) -> dict:
    return {"name": f.get("name", "token"), "label": f.get("label", ""), "secret": bool(f.get("secret") if secret is None else secret),
            "placeholder": f.get("placeholder", ""), "pattern": f.get("pattern", ""), "hint": f.get("hint", "")}


def way_of(d: dict, a: dict) -> dict:
    """One way in, as the sign-in block of its kind draws it: its label, its steps and the fields it asks; a keys way
    the names of the keys it declares (never a value); an oauth2 way `client: "owner"` (the guided setup of the
    owner's own client: a sign-in variant, not where anything runs, D50) and its setup checks, when it has them."""
    fields = []
    if a["kind"] == "token":
        fields = ([dict(LABEL_FIELD)] if several(d) else []) + [_field({**a["field"], "name": "token"}, secret=True)]
    elif a["kind"] == "form":
        fields = [_field(f) for f in a["fields"]]
    steps = a.get("steps") or d.get("steps") or []
    out = {"kind": a["kind"], "label": a.get("label") or "", "steps": list(steps), "fields": fields}
    if a["kind"] == "keys":
        out["keys"] = list(d.get("keys", []))
    elif a["kind"] == "oauth2":
        if a.get("client"):
            out["client"] = a["client"]
        if (a.get("setup") or {}).get("checks"):
            out["checks"] = [{"name": c["name"], "label": c["label"]} for c in a["setup"]["checks"]]
    elif a["kind"] == "embedded-web":
        out["url"], out["cookie"] = a["url"], a["cookie"]       # what the web view opens and the cookie it waits for
    return out


def _int(v) -> int | None:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _read_json(path: str):
    try:
        with open(path, "rb") as f:
            return json.loads(f.read(1 << 20))
    except (OSError, ValueError):
        return None


# ── the api ────────────────────────────────────────────────────────────────────────────────────
class ExtensionApi:
    def __init__(self, reg: "registry.Registry", ctx: Context | None = None):
        self.reg = reg
        self.ctx = ctx or Context()

    # -- reading
    def _rows(self, rows: list[dict] | None = None) -> dict[str, dict]:
        """connectors_more's rows (catalog and his own), by id: the state of the sign-ins it keeps. Without a More,
        the registry's own rows of the engine's connectors."""
        if rows is None:
            rows = self.ctx.more.state()["connectors"] if self.ctx.more is not None \
                else self.reg.view(self.ctx.secrets())["connectors"]
        return {row["id"]: row for row in rows}

    def _find(self, cat, cid) -> dict:
        d = cat.get(cid) if isinstance(cid, str) and registry.orch.ID_RE.fullmatch(cid) else None
        if not addressable(d):
            raise registry._unknown("No such extension")
        return d

    def overview(self, rows: list[dict] | None = None) -> dict:
        """{extensions, accounts, destinations, backup}: what GET /api/v1/connect gains."""
        cat = self.reg.catalogue()
        by = self._rows(rows)
        jobs = self._jobs(cat)
        return {"extensions": [self._view(cat, d, by.get(d["id"]), jobs) for d in cat.extensions if listed(d)],
                "accounts": [self._account(cat, d) for d in cat.accounts],
                "destinations": self.overview_destinations(cat),
                "backup": self.backup()}

    def one(self, cid: str) -> dict:
        """One extension (an account too), with the summary the approval sheet builds."""
        cat = self.reg.catalogue()
        d = self._find(cat, cid)
        out = self._view(cat, d, self._rows().get(cid), self._jobs(cat))
        script = None
        if d["place"] == "custom":
            _, script = registry._custom_text(self.reg.root, cid)
        out["summary"] = registry.summary(registry.bare(d), script)
        return out

    def _plain(self, cid: str) -> dict:
        out = self.one(cid)
        out.pop("summary", None)
        return out

    def catalog(self, cat) -> dict:
        """connectors/catalog.json: {v, extensions, accounts, destinations} as overview answers them, every one off
        and holding no value (what the apps show before the server has answered). Nothing of the host is read: an
        ExtensionApi(None) is valid on this path only, and an account is off whatever keys a host holds."""
        return {"v": 1, "extensions": [self._view(cat, d, None, {}, blank=True) for d in cat.extensions if listed(d)
                                       and d["place"] == "catalog"],
                "accounts": [{"id": d["id"], "title": d["title"], "state": "off", "accounts": [],
                              "extensions": [e["id"] for e in cat.extensions if e.get("account") == d["id"]]}
                             for d in cat.accounts],
                "destinations": self.overview_destinations(cat)}

    @staticmethod
    def overview_destinations(cat) -> list[dict]:
        return [{"id": d["id"], "title": d["title"], "blurb": d.get("blurb", ""),
                 "icon": dict(d["icon"]) if d.get("icon") else None, "state": "off"} for d in cat.destinations]

    def _account(self, cat, d: dict) -> dict:
        have = self.ctx.secrets()
        keys = [k for a in d.get("auth", []) for k in (a.get("clientKeys") or {}).values()]
        return {"id": d["id"], "title": d["title"], "state": "needs_keys" if any(not have.get(k) for k in keys) else "off",
                "accounts": [], "extensions": [e["id"] for e in cat.extensions if e.get("account") == d["id"]]}

    def _jobs(self, cat) -> dict:
        try:
            return extension_gen.jobs(cat)
        except Exception:  # noqa: BLE001 - a description whose jobs cannot be made has no next run to show
            return {}

    def _view(self, cat, d: dict, row: dict | None, jobs: dict, blank: bool = False) -> dict:
        """`blank`: the catalogue's own entry (connectors/catalog.json): the same view of an extension that is off,
        with no sign-in, no key, no setting's value, no last run and nothing in memory. Nothing is set there, so every
        key it declares is in `needs` (the state stays off: needs_keys is a live state, on but missing a key)."""
        cid = d["id"]
        have = self.ctx.secrets()
        labels = self.ctx.key_labels
        kind = signin_kind(d)
        module = (d.get("legacy") or {}).get("module")
        # connectors_more's row speaks for what it keeps (the engine's rows, the sign-ins and keys); an extension the
        # registry switches is the registry's
        if blank or (row is not None and own_switch(d) and not engine(d)):
            row = None
        accounts = [{"label": str(a.get("label", "")), "name": str(a.get("name", ""))} for a in (row or {}).get("accounts", [])]
        if not accounts and row and not blank and d["place"] != "custom" and engine(d) and self.reg.signed_in(cid, registry.bare(d)):
            accounts = [{"label": "account", "name": d["title"]}]       # one sign-in, which DELETE accounts/account ends
        if blank:
            on = False
        elif engine(d):
            on = self.reg.is_on(cid)
        elif own_switch(d) or kind == "none":
            on = self.reg.ext_on(cid, cat)
        elif kind == "keys":
            on = any(have.get(k) for k in d.get("keys", []))
        else:
            on = bool(accounts)
        missing = [k for k in d.get("keys", []) if blank or not have.get(k)]
        if row is not None:
            needs = [{"key": n["key"], "label": n.get("label") or "key"} for n in row.get("needsKeys", [])]
        else:
            needs = [{"key": k, "label": labels.get(k, "key")} for k in missing]
        login = None
        module = None if blank else module
        if module and self.ctx.switching(module):
            state, detail = "connecting", "Switching…"
        elif row is not None:
            state = ROW_STATES.get(row["state"], row["state"])
            if state == "failed" and row.get("needsSignin"):
                state = "needs_signin"
            detail = str(row.get("detail") or "")
            if row["state"] == "waiting":
                form = next((a for a in d.get("auth", []) if a["kind"] == "form"), {"kind": "form"})
                login = {"kind": form["kind"], "state": "input", "detail": detail,
                         "fields": [_field(f) for f in row.get("fields", [])]}
        elif not on:
            state, detail = "off", ""
        else:
            state, detail = self.reg._state_of(d, on), ""
        if not detail and state in EMPTY_DETAIL:          # a state that needs him never comes without its reason
            detail = EMPTY_DETAIL[state]
        if state in ("connected", "running") and on and missing and own_switch(d):
            state, detail = "needs_keys", "Needs: " + ", ".join(labels.get(k, "key") for k in missing)
        cloud = None if blank else self._cloud(d)
        if cloud:
            on, state, detail, login, accounts = cloud["on"], cloud["state"], cloud["detail"], cloud["login"], cloud["accounts"]
        ways = [way_of(d, a) for a in auths(d)]
        runs = [self._run_view(d, run, jobs) for run in d.get("runs", [])]
        actions = []
        if any(w["kind"] != "keys" for w in ways) and (not accounts or several(d)):     # keys are set in Secrets
            actions.append("signin")
        switched = own_switch(d) or kind == "none" and not engine(d)    # the registry's to switch either way
        if on and (switched or engine(d)):
            actions.append("off")
        elif not on and (switched or (engine(d) and d["place"] != "custom" and accounts)):
            actions.append("on")
        if on:
            actions += [f"{x['role']}-now" for x in runs if x["role"] and x["role"] != "signin"]
        if cloud:
            actions = cloud["actions"]
        settings = self.ctx.settings()
        said = {"reads": d["reads"]} if d.get("reads") else {}         # only what its description says
        link = (row or {}).get("link") or d.get("link")                # a link the row builds (the account view of a
        if isinstance(link, dict) and link.get("title") and link.get("url"):   # tools facet's: named for the assistant) wins
            said["link"] = {"title": link["title"], "url": link["url"]}
        return {
            **said,
            "id": cid, "title": d["title"], "blurb": d.get("blurb", ""), "icon": dict(d["icon"]) if d.get("icon") else None,
            "source": "custom" if d["place"] == "custom" else "builtin", "account": d.get("account"),
            "order": _int(d.get("order")), "facets": facets(d), "state": state, "detail": detail, "on": on,
            "needs": needs, "signin": {"ways": ways, "login": login}, "accounts": accounts,
            "stores": [{"what": s["what"], "sealed": s.get("seal") == "at-rest"} for s in d.get("stores", [])],
            "runs": runs, "memory": self._memory(d, row, blank),
            "backup": {"on": True, "schedule": d["backup"].get("schedule"), "last": self._last_backup(),
                       "destinations": []} if d.get("backup") and d["place"] != "custom" else None,
            "settings": [{"key": s["key"], "label": s.get("label", ""), "type": s["type"],
                          "value": "" if blank else str(settings.get(s["key"], s.get("default", "")))} for s in d.get("settings", [])],
            "actions": actions,
        }

    def _cloud(self, d: dict) -> dict | None:
        return self.ctx.cloud.view(d) if self.ctx.cloud is not None and self.ctx.cloud.handles(d) else None

    def _memory(self, d: dict, row: dict | None, blank: bool = False) -> dict | None:
        if blank:
            source = registry.source_of(d) if engine(d) else extension_gen.memory_source(d)
            return {"source": source, "on": False, "episodes": 0, "ready": 0} if source else None
        if engine(d):
            m = (row or {}).get("memory") or self.reg.memory(d["id"])
            return {"source": registry.source_of(d), "on": bool(m.get("on")), "episodes": max(0, int(m.get("episodes") or 0)),
                    "ready": max(0, int(m.get("ready") or 0))}
        source = extension_gen.memory_source(d)
        if not source:
            return None
        return {"source": source, "on": self.reg.sources.memory_on(source),
                "episodes": max(0, int(self.reg.episodes(source) or 0)), "ready": 0}

    def _job_name(self, d: dict, run: dict) -> str:
        return run.get("job") or f"{d['id']}-{run['id']}"

    def _run_view(self, d: dict, run: dict, jobs: dict) -> dict:
        name = self._job_name(d, run)
        last = None
        st = _read_json(os.path.join(self.ctx.state_dir, "scheduler", f"{name}.json")) \
            if self.ctx.state_dir and JOB_RE.fullmatch(name) else None
        st = st if isinstance(st, dict) else {}
        now = self.ctx.job_run(name)        # the last run asked for now, while this service has kept it
        if _int(st.get("last_end")) is not None:
            ok = st.get("result") == "success"
            why = None if ok else RUN_REASONS.get(str(st.get("result")), RUN_REASONS["failed"])
            told = st.get("said") if ok and isinstance(st.get("said"), dict) else {}
            if hasattr(action_outcome, "run_end"):      # what it did, did in part or skipped, from its own lines
                last = action_outcome.run_end(_int(st["last_end"]), ok=ok, reason=why, result=told.get("result"),
                                              partial=_said(told.get("partial")), skipped=_said(told.get("skipped")))
            else:
                last = {"at": _int(st["last_end"]), "ok": ok, "reason": why}
            if now and now["state"] in ("done", "failed") and now.get("at") is not None and abs(now["at"] - last["at"]) <= 5:
                if now["state"] == "done":
                    if last.get("state") in (None, "done", "partial"):
                        last["result"] = now["result"]
                else:
                    last["reason"] = now["reason"]
                    if "state" in last:
                        last.update(state="failed", result=None, ok=False)
        running = None
        if st.get("running") and _int(st.get("last_start")) is not None:
            running = {"since": _int(st["last_start"])}
        elif now and now["state"] in ("queued", "running"):
            running = {"since": now["since"]}
        return {"id": run["id"], "role": run.get("role"), "lastRun": last, "running": running, "now": now,
                "next": self._next(jobs.get(name), st)}

    def _next(self, job, st: dict) -> int | None:
        """When the scheduler starts it next: `every` after its last start, as it is (an overdue job answers that
        past time, the same on every read; one that never started: None), or the first minute after now that a cron
        line holds, in OWNER_TZ as the scheduler reads them (computed from the lines' hours and minutes, not by
        walking the minutes)."""
        if job is None:
            return None
        if job.every:
            start = _int(st.get("last_start"))
            return start + job.every if start is not None else None
        try:
            tz = ZoneInfo(self.ctx.settings().get("OWNER_TZ") or "UTC")
        except (ValueError, KeyError):
            tz = dt.timezone.utc
        now = dt.datetime.now(tz).replace(second=0, microsecond=0)
        best = None
        for day in range(NEXT_HORIZON_DAYS):
            date = (now + dt.timedelta(days=day)).date()
            for c in job.calendars:
                if (date.isoweekday() % 7) not in c.dow:
                    continue
                for h in sorted(c.hours):
                    later = [m for m in sorted(c.minutes)
                             if dt.datetime(date.year, date.month, date.day, h, m, tzinfo=tz) > now]
                    if later:
                        t = int(dt.datetime(date.year, date.month, date.day, h, later[0], tzinfo=tz).timestamp())
                        best = t if best is None else min(best, t)
                        break
            if best is not None:
                return best
        return None

    def _last_backup(self, with_result: bool = False) -> dict | None:
        """{at, ok} of the last backup run scripts/backup.py recorded (MYBOT_STATE_DIR/backup-status.json)."""
        st = _read_json(os.path.join(self.ctx.state_dir, "backup-status.json")) if self.ctx.state_dir else None
        if not isinstance(st, dict) or not st.get("last_backup_result"):
            return None
        ok = st["last_backup_result"] in ("ok", "partial")
        at = _int(st.get("last_backup_ok" if ok else "last_backup_failed"))
        # result: "partial" is a backup without a fresh graph snapshot (the graph was busy); `ok` stays as older apps read it
        result = {"result": st["last_backup_result"] if ok else "failed"} if with_result else {}
        return {"at": at, "ok": st["last_backup_result"] == "ok", **result} if at is not None else None

    VERIFIED_FRESH_S = 3 * 86400       # a nightly backup: three nights without a verified one is out of date

    def backup(self) -> dict:
        """The Backups page's summary, read-only in step 1: the key is not exported yet (step 2 adds the export),
        an off-server copy is set up when BACKUP_REMOTE is, and the last run. `verified` is the newest snapshot a
        restore test proved (scripts/server_proof.py); `problem` is what the apps must say first, null when none;
        `vaultKey` whether the key that opens the saved logins is the one the server had, and is in that backup."""
        settings = self.ctx.settings()
        configured = bool(settings.get("BACKUP_REMOTE"))
        base = self.ctx.state_dir
        st, unreadable = backup_page.read_status(os.path.join(base, "backup-status.json") if base else None)
        ver = server_proof.read(os.path.join(base, server_proof.VERIFIED)) if base else None
        at = _int(ver.get("verifiedAt")) if ver else None
        verified = {"at": at, "snapshotAt": ver.get("snapshotTime") if isinstance(ver.get("snapshotTime"), str)
                    else None} if at is not None else None
        if not configured:
            problem = "not_set_up"
        elif unreadable:
            problem = "unknown"           # never "fine" and never "no backups": the server can't tell
        elif st.get("last_backup_result") == "failed":
            problem = "failed"
        elif st.get("last_restore_result") == "failed":
            problem = "restore_failed"
        elif verified is None:
            problem = "not_verified"
        elif time.time() - at > self.VERIFIED_FRESH_S:
            problem = "out_of_date"
        else:
            problem = None
        ident = server_proof.read(os.path.join(base, server_proof.IDENTITY)) if base else None
        lost = ident.get("vaultKeyLost") if ident and isinstance(ident.get("vaultKeyLost"), dict) else None
        if ident is None:
            key = "unknown"
        elif lost or (ident.get("vaultKeyId") and os.environ.get("CX_VAULT_KEY")
                      and server_proof.key_id(os.environ["CX_VAULT_KEY"]) != ident["vaultKeyId"]):
            key = "lost"                  # gone or replaced since stack-init saw it, or said so then
        else:
            key = "ok"
        in_backup = {"same": True, "different": False, "absent": False}.get(ver.get("vaultKey")) if ver else None
        page = backup_page.summary(st, settings, base, self.ctx.manual_running())
        return {"keyExported": False, "offServer": configured, "last": None if unreadable else self._last_backup(True),
                "verified": verified, "problem": problem,
                "vaultKey": {"state": key, "lostAt": _int(lost.get("at")) if lost else None, "inBackup": in_backup,
                             "exported": bool(ident and _int(ident.get("vaultKeyExported")))},
                **page, **self._copies()}

    def _copies(self) -> dict:
        try:
            return self.ctx.copies_summary()
        except Exception as e:  # noqa: BLE001 - the copies never take the page down
            self.ctx.log(f"copies: the summary failed ({type(e).__name__})")
            return {}

    # -- the Backups page's two actions (scripts/backup_page.py): the connector routes them, the gateway checked the owner
    def backup_now(self) -> dict:
        return backup_page.back_up_now(self.ctx.settings(), self.ctx.state_dir, self.ctx.manual_backup,
                                       self.ctx.manual_running(), self.ctx.log)

    def backup_key_export(self, body) -> dict:
        b = body if isinstance(body, dict) else {}
        return backup_page.export_key(self.ctx.settings(), b.get("request"), self.ctx.log)

    def backup_change_destination(self, body) -> dict:
        return backup_page.change_destination(self.ctx.settings(), self.ctx.state_dir, body, self.ctx.backup_destination,
                                              self.ctx.manual_running(), self.ctx.log)

    def backup_key_confirm(self, body) -> dict:
        b = body if isinstance(body, dict) else {}
        return backup_page.confirm_key(self.ctx.settings(), b.get("typed"), self.ctx.log)

    # -- changing
    def put(self, cid: str, body) -> dict:
        b = body if isinstance(body, dict) else {}
        cat = self.reg.catalogue()
        d = self._find(cat, cid)
        changes = {"on": lambda v: self._switch(cat, d, v), "settings": lambda v: self._settings(cat, d, v),
                   "memory": lambda v: self._memory_switch(d, v), "backup": self._backup_change}
        if len(b) != 1 or next(iter(b)) not in changes:
            raise Refused(400, "bad_request", "Send one of on, settings, memory or backup.")
        (what, value), = b.items()
        changes[what](value)
        return self._plain(cid)

    @staticmethod
    def _backup_change(value) -> None:
        raise NotYet("Changing a backup")           # step 2: on, schedule and destinations (off is signed, §8.5)

    def _switch(self, cat, d: dict, on) -> None:
        cid = d["id"]
        if not isinstance(on, bool):
            raise Refused(400, "bad_request", "on is true or false.")
        if self.ctx.cloud is not None and self.ctx.cloud.handles(d):
            self.ctx.cloud.switch(d, on)
        elif d["place"] == "custom":
            if on:
                raise Refused(400, "signed_required",
                              "Turning one of your own connectors on is a signed change: confirm it on this device (connector.on)")
            self.reg.set_on(cid, False)
        elif engine(d):
            self.reg.set_on(cid, on, self.reg.digest_of(cid) if on else None)      # the catalog's own: trusted as installed
        elif own_switch(d) or signin_kind(d) == "none":
            self.reg.set_ext_on(cid, on)                                        # may finish later: the state says so
        elif signin_kind(d) == "keys":
            raise Refused(400, "bad_request", f"{d['title']} is on while its keys are set (Settings ▸ Secrets).")
        else:
            raise Refused(400, "bad_request", f"{d['title']} is on while it is signed in: remove its accounts to turn it off.")
        self.ctx.log(f"extensions: {cid} {'on' if on else 'off'}")

    def _memory_switch(self, d: dict, value) -> None:
        if not isinstance(value, dict) or set(value) != {"on"} or not isinstance(value["on"], bool):
            raise Refused(400, "bad_request", "Say whether memory is on or off.")
        if engine(d):
            self.reg.set_memory(d["id"], value["on"], "app")
        else:
            source = extension_gen.memory_source(d)
            if not source:
                raise Refused(400, "bad_request", f"{d['title']} puts nothing into memory.")
            self.reg.sources.set_memory(source, value["on"], "app")
            self.reg.refresh()
        self.ctx.log(f"extensions: {d['id']} memory {'on' if value['on'] else 'off'}")

    def _settings(self, cat, d: dict, values) -> None:
        if not isinstance(values, dict) or not values or not all(isinstance(v, str) for v in values.values()):
            raise Refused(400, "bad_request", "Each setting is sent as text.")
        mine = {s["key"]: s for s in d.get("settings", [])}
        for key, value in values.items():
            if key not in mine:
                owner = next((e["title"] for e in cat.extensions + cat.destinations
                              if any(s["key"] == key for s in e.get("settings", []))), None)
                raise Refused(400, "not_its_setting", f"{key} is {owner}'s setting." if owner else
                              f"{d['title']} has no setting {key}.")
            s = mine[key]
            pattern = TYPE_RE.get(s["type"])
            ok = len(value) <= SETTING_MAX and LINE_RE.match(value) and (pattern is None or pattern.match(value)) and \
                (not s.get("pattern") or re.search(s["pattern"], value))
            if not ok:
                raise Refused(400, "bad_value", f"{s.get('label') or key}: {s.get('help') or 'that is not in the form it has'}")
        if self.ctx.set_settings is None:
            raise NotYet("Changing settings")
        self.ctx.set_settings(dict(values))
        self.ctx.log(f"extensions: {d['id']} settings {', '.join(sorted(values))}")

    # -- sign-in
    def _handler(self, d: dict, way: str | None = None) -> "SignIn":
        ways = auths(d)
        a = next((x for x in ways if x["kind"] == way), None) if way else (ways[0] if ways else None)
        if a is None:
            if way:
                raise Refused(400, "bad_request", f"{d['title']} has no such way in.")
            return HANDLERS["none"](self, d, {"kind": "none"})
        return (RcloneSignIn if a.get("client") == "rclone" else HANDLERS[a["kind"]])(self, d, a)

    def signin_start(self, cid: str, body) -> dict:
        b = body if isinstance(body, dict) else {}
        d = self._find(self.reg.catalogue(), cid)
        values = b.get("values", {})
        if not isinstance(b.get("way"), str) or not isinstance(values, dict) or \
                not all(isinstance(k, str) and isinstance(v, str) and len(v) <= VALUE_MAX for k, v in values.items()):
            raise Refused(400, "bad_request", "Send way (one of its ways in) and values (text).")
        label = b.get("label", "")
        if not isinstance(label, str):
            raise Refused(400, "bad_request", "label is text.")
        handler = self._handler(d, b["way"])
        self.ctx.log(f"extensions: {cid} sign-in ({handler.kind})")
        login = handler.start(values, label, b)
        out = self._plain(cid)
        if login is not None:
            out["signin"]["login"] = login
        return out

    def signin(self, cid: str) -> dict:
        return self._plain(cid)["signin"]

    def signin_input(self, cid: str, body) -> dict:
        b = body if isinstance(body, dict) else {}
        values = b.get("values")
        if not isinstance(values, dict) or not all(isinstance(v, str) and len(v) <= VALUE_MAX for v in values.values()):
            raise Refused(400, "bad_request", "Each answer is sent as text.")
        d = self._find(self.reg.catalogue(), cid)
        handler = next((h for h in (self._handler(d, a["kind"]) for a in auths(d)) if h.waiting()), None)
        if handler is None:
            raise Refused(409, "wrong_state", "No sign-in is waiting for anything.")
        handler.input(values)
        return self._plain(cid)

    def signin_cancel(self, cid: str) -> dict:
        d = self._find(self.reg.catalogue(), cid)
        for a in auths(d):
            self._handler(d, a["kind"]).cancel()
        return self.signin(cid)

    def signin_setup(self, cid: str, check: str, body) -> dict:
        if not isinstance(check, str) or not CHECK_RE.fullmatch(check):
            raise registry._unknown("No such check")
        d = self._find(self.reg.catalogue(), cid)
        return self._handler(d).setup(check, body if isinstance(body, dict) else {})

    def remove_account(self, cid: str, label: str) -> dict:
        d = self._find(self.reg.catalogue(), cid)
        view = self._plain(cid)
        if not isinstance(label, str) or label not in {a["label"] for a in view["accounts"]}:
            raise registry._unknown("No such account")
        if d["place"] == "custom":
            raise Refused(400, "signed_required", "Your own connectors are deleted with a signed change.")
        self._handler(d).remove(label)
        self.ctx.log(f"extensions: {cid} account removed")
        return self._plain(cid)

    # -- runs
    def run(self, cid: str, run_id: str) -> dict:
        cat = self.reg.catalogue()
        d = self._find(cat, cid)
        run = next((x for x in d.get("runs", []) if x["id"] == run_id), None)
        if run is None:
            raise registry._unknown("No such run")
        if run.get("role") == "signin":
            raise Refused(400, "bad_request", "A sign-in run starts with the sign-in.")
        if not self.reg.ext_on(cid, cat):
            raise Refused(409, "wrong_state", f"{d['title']} is off: turn it on first.")
        name = self._job_name(d, run)
        if self.ctx.run_job is None or not JOB_RE.fullmatch(name):
            raise NotYet("Starting a run")
        source = registry.source_of(d) if engine(d) else extension_gen.memory_source(d)
        count = (lambda: self.reg.episodes(source)) if source else None
        takes_count = "count" in inspect.signature(self.ctx.run_job).parameters
        out = self.ctx.run_job(name, count=count) if takes_count else self.ctx.run_job(name)
        self.ctx.log(f"extensions: {cid} run {run_id} started")
        outcome = out if isinstance(out, dict) and not action_outcome.check(out) else action_outcome.queued(time.time())
        return {"ok": True, "job": name, **outcome}

    def upload(self, cid: str) -> dict:
        self._find(self.reg.catalogue(), cid)
        raise NotYet("Uploading to an extension")


# ── one handler per sign-in kind ───────────────────────────────────────────────────────────────
class SignIn:
    """A sign-in kind's server side for one extension: start, what it waits for, cancel, an owner client's setup
    check, removing an account. Each delegates to the code that does it today."""
    kind = ""

    def __init__(self, api: ExtensionApi, d: dict, way: dict):
        self.api, self.d, self.way = api, d, way
        self.cid = d["id"]

    @property
    def more(self):
        """connectors_more's More, for a catalog extension it lists; else None."""
        m = self.api.ctx.more
        return m if m is not None and self.d["place"] == "catalog" and self.cid in getattr(m, "ids", lambda: ())() else None

    def _signed(self, what: str) -> Refused:
        return Refused(400, "signed_required", f"{what} of your own connectors comes with its approval, a signed change.")

    def start(self, values: dict, label: str, body: dict) -> dict | None:
        raise Refused(400, "bad_request", f"{self.d['title']} needs no sign-in.")

    def waiting(self) -> bool:
        return False

    def input(self, values: dict) -> None:
        raise Refused(409, "wrong_state", "No sign-in is waiting for anything.")

    def cancel(self) -> None:
        return None

    def setup(self, check: str, body: dict) -> dict:
        raise Refused(400, "bad_request", f"{self.d['title']} has no setup.")

    def remove(self, label: str) -> None:
        raise registry._unknown("No such account")


class NoSignIn(SignIn):
    kind = "none"


class KeysSignIn(SignIn):
    kind = "keys"

    def start(self, values, label, body):
        raise Refused(400, "bad_request", "Set its key in Settings ▸ Secrets")

    def remove(self, label):
        raise Refused(400, "bad_request", "Clear its key in Settings ▸ Secrets")


class TokenSignIn(SignIn):
    kind = "token"

    def start(self, values, label, body):
        if self.d["place"] == "custom":
            raise self._signed("The token")
        if "token" not in values:
            raise Refused(400, "bad_value", f"{self.way['field']['label']}: paste it.")
        if several(self.d):
            if self.more is None:
                raise NotYet("Signing in to several accounts here")
            self.more.connect(self.cid, {"label": label, "token": values["token"]})
        else:
            self.api.reg.set_token(self.cid, values["token"])
        return None

    def remove(self, label):
        if self.more is not None:
            self.more.disconnect(self.cid, label)
        else:
            self.api.reg.disconnect(self.cid)


class FormSignIn(SignIn):
    kind = "form"

    def start(self, values, label, body):
        if self.d["place"] == "custom":
            raise self._signed("The sign-in")
        if self.more is None:
            raise NotYet("This sign-in")
        self.more.connect(self.cid, values)
        return None

    def waiting(self):
        return self.more is not None and self.more.waiting(self.cid)

    def input(self, values):
        self.more.connect(self.cid, values)

    def cancel(self):
        if self.more is not None:
            self.more.cancel(self.cid)

    def remove(self, label):
        if self.more is not None:
            self.more.disconnect(self.cid, label)
        else:
            self.api.reg.disconnect(self.cid)


class OAuth2SignIn(SignIn):
    kind = "oauth2"

    def _owner_client(self):
        if self.way.get("client") == "owner":
            raise NotYet("The guided setup of your own client")

    def start(self, values, label, body):
        self._owner_client()
        device, redirect = body.get("device"), body.get("redirect")
        if not isinstance(device, str) or not device or not isinstance(redirect, str) or not redirect:
            raise Refused(400, "bad_request", "This sign-in came without its device or its way back to the app.")
        url = self.api.reg.oauth_start(self.cid, device, redirect)
        return {"kind": self.kind, "state": "open_url", "detail": "", "fields": [], "url": url}

    def setup(self, check, body):
        self._owner_client()
        return super().setup(check, body)

    def remove(self, label):
        self._owner_client()
        if self.more is not None:
            self.more.disconnect(self.cid, label)
        else:
            self.api.reg.disconnect(self.cid)


class RcloneSignIn(SignIn):
    """rclone's own client: the app takes the provider's answer on his device and sends it as the sign-in's input."""
    kind = "oauth2"

    @property
    def cloud(self):
        if self.api.ctx.cloud is None:
            raise NotYet("This sign-in")
        return self.api.ctx.cloud

    def start(self, values, label, body):
        self.cloud.start(self.d)

    def waiting(self):
        return self.api.ctx.cloud is not None and self.cloud.waiting(self.cid)

    def input(self, values):
        self.cloud.input(self.d, values)

    def cancel(self):
        self.cloud.cancel(self.cid)

    def remove(self, label):
        self.cloud.remove(self.d)


class DeviceLinkSignIn(SignIn):
    kind = "device-link"

    def start(self, values, label, body):
        raise NotYet("Linking Suslik as a device")

    def setup(self, check, body):
        raise NotYet("Linking Suslik as a device")

    def remove(self, label):
        raise NotYet("Linking Suslik as a device")


class EmbeddedWebSignIn(SignIn):
    kind = "embedded-web"

    def start(self, values, label, body):
        raise NotYet("Signing in through a web view")

    def setup(self, check, body):
        raise NotYet("Signing in through a web view")

    def remove(self, label):
        raise NotYet("Signing in through a web view")


HANDLERS: dict[str, type[SignIn]] = {h.kind: h for h in (NoSignIn, KeysSignIn, TokenSignIn, FormSignIn, OAuth2SignIn,
                                                         DeviceLinkSignIn, EmbeddedWebSignIn)}
