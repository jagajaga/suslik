#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Client of the host's self-administration service: writes one request file, waits for the
result file, prints it. It holds no power of its own - the host validates every request and
asks the owner before anything changes (docs/SELF_ADMIN.md).

    selfadmin.py <verb> [arguments] [--reason "why"] [--wait SECONDS]
    selfadmin.py result <id>            read the outcome of an earlier request again
    selfadmin.py verbs                  the list below

Standard library only; runs on Python 3.11.
"""
import json
import os
import secrets
import sys
import time

BASE = os.environ.get("SELFADMIN_DIR") or os.path.expanduser("~/.openclaw/selfadmin")
# verb -> the names of its positional arguments, in order
VERBS = {
    "status": [], "health": [], "config.show": [], "updates": [], "backup.status": [], "grants": [],
    "pending": [], "audit": [],
    "logs": ["target"], "explain": ["key"],
    "lock": [], "grant.revoke": ["id"], "cancel": ["id"],
    "google.relink": ["label"], "secret.request": ["key"],
    "job.run": ["name"], "restart": ["service"], "module.set": ["name", "state"],
    "skill.set": ["name", "state"], "setting.set": ["key", "value"], "undo": ["id"],
    "update.apply": ["component", "version"], "code.propose": [], "code.apply": ["proposal"],
    "policy.set": ["key", "value"],
    "logins.sites": [], "login": ["origin"], "site.logout": ["origin"], "purchase.confirm": [],
    "pay.status": [], "pay.summary": [], "pay.fill": ["ref"], "pay.check": ["ref"], "pay.settings": [],
    "openclaw.update": [], "openclaw.update.status": [],
    "module.diagnose": ["name"], "module.history": ["name"], "module.restart": ["name"], "module.recreate": ["name"],
    "module.switch": ["name", "state"], "module.rollback": ["name"],
    "module.settings": ["name", "container", "field", "value"], "module.build": ["name"], "module.update": ["candidate"],
}
OPTIONS = {"logs": ["since", "lines"], "login": ["account"], "logins.sites": ["site"], "code.propose": ["title", "summary", "patch-file", "file"],
           "purchase.confirm": ["origin", "selector", "button-text", "what", "when", "amount", "currency"],
           "pay.summary": ["origin", "merchant", "items", "delivery", "amount", "currency", "button-text"],
           "pay.settings": ["per-payment", "monthly", "enabled"],
           "openclaw.update": ["version"], "module.diagnose": ["lines"], "module.build": ["patch-file"]}
NEEDS_REASON = {"job.run", "restart", "module.set", "skill.set", "setting.set", "undo", "update.apply",
                "code.apply", "policy.set", "login", "purchase.confirm", "module.restart", "module.recreate",
                "module.switch", "module.rollback", "module.settings", "module.update"}


def fail(message):
    print(json.dumps({"state": "client_error", "ok": False, "message": message}, indent=1))
    sys.exit(2)


def parse(argv):
    if not argv or argv[0] in ("-h", "--help", "verbs"):
        lines = []
        for verb in sorted(VERBS):
            words = [verb] + ["<" + a + ">" for a in VERBS[verb]] + ["[--" + o + " ...]" for o in OPTIONS.get(verb, [])]
            lines.append("  " + " ".join(words) + ("   --reason \"...\"" if verb in NEEDS_REASON else ""))
        print(__doc__ + "\n" + "\n".join(lines))
        sys.exit(0)
    verb, rest = argv[0], argv[1:]
    if verb == "result":
        if len(rest) != 1:
            fail("usage: result <id>")
        return verb, {"id": rest[0]}, "", 5.0
    if verb not in VERBS:
        fail("unknown verb; run `selfadmin.py verbs`")
    positional, flags, i = [], {}, 0
    while i < len(rest):
        word = rest[i]
        if word.startswith("--"):
            if i + 1 >= len(rest):
                fail("option " + word + " needs a value")
            flags.setdefault(word[2:], []).append(rest[i + 1])
            i += 2
        else:
            positional.append(word)
            i += 1
    names = VERBS[verb]
    if len(positional) != len(names):
        fail(verb + " takes: " + (" ".join("<" + n + ">" for n in names) or "no arguments"))
    args = dict(zip(names, positional))
    reason = " ".join(flags.pop("reason", [""]))
    wait = float(flags.pop("wait", ["40"])[0])
    for name, values in flags.items():
        if name not in OPTIONS.get(verb, []):
            fail("unknown option --" + name + " for " + verb)
        if name == "lines":
            args["lines"] = int(values[0])
        elif name == "patch-file":
            with open(values[0], encoding="utf-8") as f:
                args["patch"] = f.read()
        elif name == "file":                     # --file repo/relative/path=local/file  (repeatable)
            files = args.setdefault("files", {})
            for value in values:
                target, sep, source = value.partition("=")
                if not sep:
                    fail("--file takes repo/path=local/file")
                with open(source, encoding="utf-8") as f:
                    files[target] = f.read()
        else:
            args[name.replace("-", "_")] = values[0]
    if verb == "code.propose":
        wait = max(wait, 900.0)
    if verb == "module.diagnose":
        wait = max(wait, 120.0)                  # the host reads every container, its log and its own check                  # the host runs the tests before it answers
    if verb in ("logins.sites", "login", "purchase.confirm", "pay.summary", "pay.check"):
        wait = max(wait, 120.0)
    if verb in ("openclaw.update", "openclaw.update.status"):
        wait = max(wait, 120.0)                  # the host asks the gateway and GitHub before it answers
    if verb == "pay.fill":
        wait = max(wait, 240.0)                  # types the card, presses pay, waits for the bank                  # the host works in the browser before it answers
    return verb, args, reason, wait


def read_result(rid):
    try:
        with open(os.path.join(BASE, "results", rid + ".json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def main(argv):
    verb, args, reason, wait = parse(argv)
    if verb == "result":
        out = read_result(args["id"])
        print(json.dumps(out or {"state": "unknown", "ok": False, "message": "no result with this id (yet)"},
                         ensure_ascii=False, indent=1))
        return 0
    inbox = os.path.join(BASE, "requests")
    if not os.path.isdir(inbox):
        fail("self-administration is not installed on this host; say so plainly")
    rid = secrets.token_hex(10)
    request = {"id": rid, "verb": verb, "args": args, "ts": int(time.time())}
    if reason:
        request["reason"] = reason
    tmp_dir = os.path.join(BASE, "tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    tmp = os.path.join(tmp_dir, rid + ".json")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(request, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(inbox, rid + ".json"))      # appears complete, or not at all
    deadline = time.time() + wait
    out = None
    while time.time() < deadline:
        out = read_result(rid)
        if out is not None:
            break
        time.sleep(0.4)
    if out is None:
        out = {"id": rid, "state": "no_answer", "ok": False,
               "message": "The host service did not answer in time. Do not retry in a loop: "
                          "`selfadmin.py result " + rid + "` later, or tell the owner it may not be running."}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if out.get("ok") or out.get("state") == "pending" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
