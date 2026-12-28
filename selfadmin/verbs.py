# SPDX-License-Identifier: AGPL-3.0-only
"""The fixed list of things the assistant may ask for, and the strict shape of each request.

A request is JSON: {"id", "verb", "args", "reason", "ts"}. Anything else in it - an unknown
verb, an extra field at either level, a value outside its pattern or list - rejects the whole
request. There is no field that carries an approval: approvals never come from this side.

Tiers
  read     runs at once; returns redacted, size-capped information
  safe     runs at once; can only reduce what self-administration may do (lock, revoke, cancel)
  link     runs at once; changes nothing: the host sends the owner a link to their own panel,
           and what the owner types there is the approval
  propose  runs at once in a sandbox without network; produces a summary, changes nothing live
  low      needs the owner's approval; the owner may grant "always allow" for one kind
  high     needs the owner's approval every time
  pay      runs at once; the host's own gate decides (selfadmin/payments.py): the owner's card is
           used only after the owner approved that exact summary in his own words in his chat
  owner    runs at once, with no approval step, when the host itself finds that the owner just
           asked for it in his own chat (selfadmin/selfupdate.py): the gateway updating itself
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

ID_RE = re.compile(r"^[a-f0-9]{16,24}$")
TOP_KEYS = {"id", "verb", "args", "reason", "ts"}
MAX_REASON = 500
NAME = r"^[a-z][a-z0-9-]{0,40}$"
COMMIT_SUBJECT = re.compile(
    r"^(feat|fix|perf|test|docs|refactor|chore)(\([a-z0-9][a-z0-9_-]{0,30}\))?: [a-z][^\n\r\t]{2,68}[^\s.]$")

# Modules the assistant may switch. Never the panel (`auth`: approvals live there), never
# backups, never the network modules, never self-administration itself.
MODULES_SWITCHABLE = ("telegram", "whatsapp", "gmail", "calendar", "meetings", "people", "proactive")
# Services of this stack it may restart. Not the graph database (memgraph): stopping it under a
# writer or a backup costs data; a human does that.
SERVICES_RESTARTABLE = ("openclaw-gateway", "graphiti-mcp", "graphiti-proxy", "graph-tools",
                        "graph-tools-proxy", "graph-ui", "media-proxy", "google-actions")
UPDATE_COMPONENTS = ("openclaw",)

_MODEL = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$"
# A page's origin as the assistant names it. The real checks (https, look-alikes, the site the
# vault knows) are made by selfadmin/domains.py, which explains a refusal; this only bounds it.
ORIGIN = r"^[A-Za-z][A-Za-z0-9+.-]{1,10}://[^\s/?#]{1,260}/?$"


def _int_range(lo: int, hi: int):
    def check(value: str, ctx) -> str:
        if not re.fullmatch(r"\d{1,4}", value) or not lo <= int(value) <= hi:
            return f"must be a whole number from {lo} to {hi}"
        return ""
    return check


def _pattern(regex: str, what: str):
    def check(value: str, ctx) -> str:
        return "" if re.fullmatch(regex, value) else f"must be {what}"
    return check


def _timezone(value: str, ctx) -> str:
    from zoneinfo import ZoneInfo
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_+-]{0,30}(/[A-Za-z0-9_+-]{1,30}){0,2}", value):
        return "must be an IANA time zone name"
    try:
        ZoneInfo(value)
    except Exception:
        return "is not a known time zone"
    return ""


def _account_label(value: str, ctx) -> str:
    return "" if value in ctx.get("google_labels", []) else "must be one of the linked account labels"


# Settings the assistant may change: NON-secret values that tune behaviour and that no
# guardrail depends on. Paths, addresses of services and endpoints, identity, anything named
# in docs/SECURITY.md, and every SELFADMIN_* key are absent on purpose.
SETTINGS: dict[str, tuple] = {
    "PROACTIVE_MODEL": (_pattern(_MODEL, "a model name"), "model for briefs and nudges; used at the next run"),
    "GRAPH_LLM_MODEL": (_pattern(_MODEL, "a model name"), "model for graph extraction; used at the next import"),
    "OWNER_TZ": (_timezone, "fallback time zone"),
    "BOT_NAME": (_pattern(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,30}$", "a short plain name"),
                 "the assistant's name in host notifications"),
    "GOOGLE_PRIMARY_ACCOUNT": (_account_label, "which linked Google account is primary"),
    "NUDGE_QUIET_DAYS": (_int_range(14, 365), "days of silence before a keep-in-touch nudge"),
    "NUDGE_RENUDGE_DAYS": (_int_range(7, 365), "days before the same person is suggested again"),
    "HEALTH_DISK_WARN_PCT": (_int_range(70, 94), "disk usage that raises a warning"),
}

POLICY: dict[str, tuple] = {
    "expiry_minutes": (_int_range(5, 240), "how long a request waits for approval"),
    "max_pending": (_int_range(1, 10), "requests that may wait at once"),
    "changes_per_hour": (_int_range(1, 30), "state-changing requests per hour"),
    "always_allow": (_pattern(r"^(on|off)$", "on or off"), "whether \"always allow\" is offered at all"),
}


@dataclass(frozen=True)
class Arg:
    pattern: str | None = None          # full-match regex for a string
    choices: str | None = None          # name of a list in the validation context
    required: bool = True
    max_len: int = 200
    kind: str = "str"                   # str | int | text | files
    lo: int = 0
    hi: int = 0


@dataclass(frozen=True)
class Verb:
    tier: str
    args: dict = field(default_factory=dict)
    say: str = ""                       # the human sentence; {arg} placeholders
    kind_arg: str | None = None         # the argument that names the "kind" for always-allow
    grantable: bool = True


VERBS: dict[str, Verb] = {
    # -- read
    "status": Verb("read", say="show services, jobs, versions, disk and memory"),
    "health": Verb("read", say="show the health monitor's current problems"),
    "logs": Verb("read", {"target": Arg(NAME), "since": Arg(r"^\d{1,3}[mhd]$", required=False),
                          "lines": Arg(kind="int", lo=1, hi=400, required=False)},
                 say="read the redacted log of {target}"),
    "config.show": Verb("read", say="show non-secret settings and which secret keys are set"),
    "updates": Verb("read", say="show which software is behind"),
    "backup.status": Verb("read", say="show the state of backups"),
    "explain": Verb("read", {"key": Arg(r"^[a-z][A-Za-z0-9:._ ()-]{0,80}$")}, say="explain the problem {key}"),
    "grants": Verb("read", say="list the standing \"always allow\" grants"),
    "pending": Verb("read", say="list requests waiting for approval"),
    "audit": Verb("read", say="show the last audit lines"),
    # -- safe: only ever reduces what can happen
    "lock": Verb("safe", say="lock self-administration until the owner unlocks it"),
    "grant.revoke": Verb("safe", {"id": Arg(r"^[a-f0-9]{8}$")}, say="revoke the standing grant {id}"),
    "cancel": Verb("safe", {"id": Arg(ID_RE.pattern)}, say="cancel the waiting request {id}"),
    # -- link: the host sends the owner a link to their own panel
    "google.relink": Verb("link", {"label": Arg(choices="google_labels")},
                          say="send you the panel link to sign in to the Google account \"{label}\" again"),
    "secret.request": Verb("link", {"key": Arg(choices="secret_keys")},
                           say="send you the panel link to type a new value for {key}"),
    # -- propose: sandboxed, changes nothing live
    "code.propose": Verb("propose", {"title": Arg(COMMIT_SUBJECT.pattern, max_len=90),
                                     "summary": Arg(kind="text", required=False, max_len=2000),
                                     "patch": Arg(kind="text", required=False, max_len=400_000),
                                     "files": Arg(kind="files", required=False),
                                     # a rework of the declared local change an update waits for (scripts/patches.py)
                                     "replaces": Arg(r"^\d{2,3}-[a-z0-9][a-z0-9-]{0,48}$", required=False),
                                     # an image patch (openclaw-browser/patches/): the OpenClaw release to build and
                                     # test it against when an update waits for it; default the running version
                                     "openclaw": Arg(r"^\d{4}\.\d{1,2}\.\d{1,3}$", required=False)},
                         say="prepare a code change \"{title}\" in a sandbox"),
    # -- low
    "job.run": Verb("low", {"name": Arg(choices="jobs")}, say="run the job {name} now", kind_arg="name"),
    "restart": Verb("low", {"service": Arg(choices="services")}, say="restart the service {service}",
                    kind_arg="service"),
    "module.set": Verb("low", {"name": Arg(choices="modules"), "state": Arg(r"^(on|off)$")},
                       say="switch the module {name} {state}", kind_arg="name"),
    "skill.set": Verb("low", {"name": Arg(choices="skills"), "state": Arg(r"^(on|off)$")},
                      say="switch the skill {name} {state}", kind_arg="name"),
    "setting.set": Verb("low", {"key": Arg(choices="settings"), "value": Arg(max_len=80)},
                        say="set the setting {key} to \"{value}\"", kind_arg="key"),
    "undo": Verb("low", {"id": Arg(ID_RE.pattern)}, say="undo the change made by request {id}", grantable=False),
    # -- high
    "update.apply": Verb("high", {"component": Arg(choices="update_components"),
                                  "version": Arg(r"^[0-9][0-9A-Za-z._-]{0,30}$")},
                         say="upgrade {component} to version {version} (backup first, roll back on failure)"),
    "code.apply": Verb("high", {"proposal": Arg(ID_RE.pattern)},
                       say="add the proposed code change {proposal} to this installation's local changes"),
    "policy.set": Verb("high", {"key": Arg(choices="policy_keys"), "value": Arg(max_len=20)},
                       say="change the self-administration policy {key} to \"{value}\""),
    # -- logins and payments (docs/modules/logins.md); switched on by LOGINS=on
    "logins.sites": Verb("read", {"site": Arg(r"^[A-Za-z0-9.-]{3,253}$", required=False)}, say="list the sites I have a login for (no secrets)"),
    "site.logout": Verb("safe", {"origin": Arg(ORIGIN)}, say="log out of {origin} and clear its cookies"),
    "login": Verb("low", {"origin": Arg(ORIGIN), "account": Arg(r"^[^<>\"\n]{1,80}$", required=False)}, say="log in to {origin} with your saved login"),
    "purchase.confirm": Verb("high", {"origin": Arg(ORIGIN), "selector": Arg(kind="text", max_len=300),
                                      "button_text": Arg(kind="text", max_len=80), "what": Arg(kind="text", max_len=200),
                                      "when": Arg(kind="text", max_len=80, required=False),
                                      "amount": Arg(r"^\d{1,7}(\.\d{1,2})?$"), "currency": Arg(r"^[A-Z]{3}$")},
                             say="press \"{button_text}\" on {origin}: {what}, {amount} {currency}"),
    # -- payments by the owner's words (selfadmin/payments.py); switched on in the owner's panel
    "pay.status": Verb("read", say="show the payment settings (card brand and last 4, limits)"),
    "pay.summary": Verb("pay", {"origin": Arg(ORIGIN), "merchant": Arg(kind="text", max_len=80),
                                "items": Arg(kind="text", max_len=200), "delivery": Arg(kind="text", max_len=160, required=False),
                                "amount": Arg(r"^\d{1,7}(\.\d{1,2})?$"), "currency": Arg(r"^[A-Z]{3}$"),
                                "button_text": Arg(kind="text", max_len=80, required=False)},
                        say="prepare a payment of {amount} {currency} on {origin} for the owner to approve"),
    "pay.fill": Verb("pay", {"ref": Arg(r"^PAY-[A-Z2-9]{4}$")},
                     say="pay {ref} with the owner's card, if he approved it in his own words"),
    "pay.check": Verb("read", {"ref": Arg(r"^PAY-[A-Z2-9]{4}$")}, say="read the outcome of payment {ref}"),
    "pay.settings": Verb("pay", {"per_payment": Arg(r"^\d{1,6}([.,]\d{1,2})?$", required=False),
                                 "monthly": Arg(r"^\d{1,6}([.,]\d{1,2})?$", required=False),
                                 "enabled": Arg(r"^(on|off)$", required=False)},
                         say="change the payment settings exactly as the owner just said in chat"),
}
# -- the module doctor (selfadmin/modcare.py): the owner's own modules, by their id
_MOD = Arg(choices="owner_modules")
VERBS.update({
    "module.diagnose": Verb("read", {"name": _MOD, "lines": Arg(kind="int", lo=1, hi=300, required=False)},
                            say="look at what is wrong with the module {name}"),
    "module.history": Verb("read", {"name": _MOD}, say="show what was done to the module {name}"),
    "module.restart": Verb("low", {"name": _MOD}, say="restart the module {name}", kind_arg="name"),
    "module.recreate": Verb("low", {"name": _MOD}, say="recreate the containers of the module {name}", kind_arg="name"),
    "module.switch": Verb("low", {"name": _MOD, "state": Arg(r"^(on|off)$")}, say="switch the module {name} {state}",
                          grantable=False),
    "module.rollback": Verb("low", {"name": _MOD}, say="undo the last change to the module {name}", grantable=False),
    "module.settings": Verb("high", {"name": _MOD, "container": Arg(NAME),
                                     "field": Arg(r"^(env\.[A-Z][A-Z0-9_]{0,63}|memory|pids|image)$"),
                                     "value": Arg(max_len=300)},
                            say="set {field} of {container} in the module {name} to \"{value}\""),
    "module.build": Verb("propose", {"name": _MOD, "patch": Arg(kind="text", required=False, max_len=400_000)},
                         say="build a new version of the module {name} in a sandbox"),
    "module.update": Verb("high", {"candidate": Arg(r"^[a-f0-9]{12}$")},
                          say="switch a module to its new version {candidate} (the old one is kept; rolled back by "
                              "itself if it does not answer)"),
})
VERBS.update({
    # -- the gateway updates itself on the owner's word in chat (selfadmin/selfupdate.py)
    "openclaw.update": Verb("owner", {"version": Arg(r"^(latest|\d{4}\.\d{1,2}\.\d{1,3})$", required=False)},
                            say="update OpenClaw, because the owner just asked for it in chat"),
    "openclaw.update.status": Verb("read", say="show how the last self-update went, what is behind and what is new"),
})
LOGIN_VERBS = ("logins.sites", "login", "purchase.confirm")

NEEDS_APPROVAL = ("low", "high")
# Anything a chat client would turn into a link. The reason is shown to the owner beside the
# host's own approval link; it must not be able to offer another one. A scheme or a leading
# "www.", or a dotted name whose last label is a top-level domain of the public suffix list
# (any of them, not a chosen few); without the list, every dotted name (fail closed).
_SCHEMED = re.compile(r"\S*(?:://|www\.)\S*", re.I)
_DOTTED = re.compile(r"\b[\w-]+(?:\.[\w-]+)*\.([\w-]{2,63})\b\S*", re.I)


def _tlds() -> frozenset | None:
    from . import domains
    try:
        psl = domains.suffixes()
    except domains.Refused:
        return None
    return frozenset(r.rsplit(".", 1)[-1] for r in psl.rules | psl.wild)


class _Links:
    """`LINK.sub(repl, text)`: every link-like part of `text` replaced."""

    def sub(self, repl: str, text: str) -> str:
        text = _SCHEMED.sub(repl, text)
        tlds = _tlds()
        return _DOTTED.sub(lambda m: repl if tlds is None or m.group(1).lower() in tlds
                           or m.group(1).lower().startswith("xn--") else m.group(0), text)


LINK = _Links()


class Invalid(ValueError):
    pass


def digest(verb: str, args: dict) -> str:
    """What an approval is bound to: the verb and its exact arguments."""
    blob = json.dumps({"verb": verb, "args": args}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]


def _plain(value: str) -> bool:
    return all(ch.isprintable() for ch in value)


def validate(req, ctx: dict) -> tuple[str, dict, str]:
    """(verb, args, reason) of a well-formed request; raises Invalid with a message that never
    echoes a value from the request."""
    if not isinstance(req, dict):
        raise Invalid("the request must be a JSON object")
    extra = set(req) - TOP_KEYS
    if extra:
        raise Invalid(f"{len(extra)} unknown top-level field(s); allowed: {sorted(TOP_KEYS)}")
    rid = req.get("id")
    if not isinstance(rid, str) or not ID_RE.match(rid):
        raise Invalid("id must be 16-24 lowercase hex characters")
    verb = req.get("verb")
    if not isinstance(verb, str) or verb not in VERBS:
        raise Invalid("unknown verb; allowed: " + ", ".join(sorted(VERBS)))
    reason = req.get("reason", "")
    if not isinstance(reason, str) or len(reason) > MAX_REASON:
        raise Invalid(f"reason must be text of at most {MAX_REASON} characters")
    reason = " ".join("".join(ch if ch.isprintable() else " " for ch in reason).split())
    reason = LINK.sub("[link removed]", reason)       # the owner reads this next to a real link
    if "ts" in req and not (isinstance(req["ts"], (int, float)) and not isinstance(req["ts"], bool)):
        raise Invalid("ts must be a number")
    spec = VERBS[verb]
    args = req.get("args", {})
    if not isinstance(args, dict):
        raise Invalid("args must be an object")
    unknown = set(args) - set(spec.args)
    if unknown:
        raise Invalid(f"{verb}: {len(unknown)} unknown argument(s); allowed: {sorted(spec.args)}")
    clean: dict = {}
    for name, arg in spec.args.items():
        if name not in args:
            if arg.required:
                raise Invalid(f"{verb}: argument {name} is required")
            continue
        clean[name] = _check_arg(verb, name, arg, args[name], ctx)
    if verb in ("setting.set", "policy.set"):
        table = SETTINGS if verb == "setting.set" else POLICY
        problem = table[clean["key"]][0](clean["value"], ctx)
        if problem:
            raise Invalid(f"{verb}: the value for {clean['key']} {problem}")
    if verb == "code.propose" and ("patch" in clean) == ("files" in clean):
        raise Invalid("code.propose: give exactly one of patch / files")
    if spec.tier in NEEDS_APPROVAL and len(reason) < 8:
        raise Invalid(f"{verb}: a reason is required (say in a sentence why this change is needed)")
    return verb, clean, reason


def _check_arg(verb: str, name: str, arg: Arg, value, ctx: dict):
    where = f"{verb}: argument {name}"
    if arg.kind == "int":
        if isinstance(value, bool) or not isinstance(value, int) or not arg.lo <= value <= arg.hi:
            raise Invalid(f"{where} must be a whole number from {arg.lo} to {arg.hi}")
        return value
    if arg.kind == "files":
        if not isinstance(value, dict) or not 1 <= len(value) <= 20:
            raise Invalid(f"{where} must map 1 to 20 paths to file contents")
        total = 0
        for path, content in value.items():
            if not isinstance(path, str) or not isinstance(content, str) or len(path) > 200:
                raise Invalid(f"{where}: paths and contents must be text")
            total += len(content)
        if total > 400_000:
            raise Invalid(f"{where}: more than 400000 characters in total")
        return dict(value)
    if not isinstance(value, str):
        raise Invalid(f"{where} must be text")
    if len(value) > arg.max_len:
        raise Invalid(f"{where} is longer than {arg.max_len} characters")
    if arg.kind == "text":
        if "\x00" in value:
            raise Invalid(f"{where} contains a NUL character")
        return value
    if not value or not _plain(value) or value != value.strip():
        raise Invalid(f"{where} must be plain text without control characters")
    if any(ch in value for ch in '"$\\`'):
        raise Invalid(f"{where} may not contain quotes, $, a backslash or a backtick")
    if arg.pattern and not re.fullmatch(arg.pattern, value):
        raise Invalid(f"{where} has the wrong form")
    if arg.choices is not None:
        allowed = list(ctx.get(arg.choices, []))
        if value not in allowed:
            raise Invalid(f"{where} is not one of: {', '.join(sorted(allowed)) or '(nothing is available)'}")
    return value


def sentence(verb: str, args: dict) -> str:
    if verb == "login" and args.get("account"):
        return f"log in to {args['origin']} as {args['account']} with your saved login"
    shown = {k: (v if isinstance(v, (str, int)) else "...") for k, v in args.items()}
    try:
        return VERBS[verb].say.format(**shown)
    except (KeyError, IndexError):
        return VERBS[verb].say


def kind_of(verb: str, args: dict) -> str | None:
    """The "kind" an always-allow grant covers: the verb plus the thing it acts on."""
    spec = VERBS[verb]
    if verb == "login":                 # one site: "always allow logging in to rec.us"
        from . import domains
        try:
            site = domains.site_of_url(args["origin"])
            return f"login:{site}:{args['account']}" if args.get("account") else f"login:{site}"
        except domains.Refused:
            return None
    if spec.tier != "low" or not spec.grantable or not spec.kind_arg:
        return None
    return f"{verb}:{args[spec.kind_arg]}"


def public_args(args: dict) -> dict:
    """Arguments as they are stored and shown: large bodies replaced by their size."""
    out = {}
    for k, v in args.items():
        if isinstance(v, dict):
            out[k] = {p: f"<{len(c)} characters>" for p, c in v.items()}
        elif isinstance(v, str) and len(v) > 300:
            out[k] = f"<{len(v)} characters>"
        else:
            out[k] = v
    return out
