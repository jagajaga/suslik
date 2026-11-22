#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""End-to-end run of self-administration on a real host without touching its configuration and
without messaging the owner.

    python3 tests/e2e/selfadmin_dryrun.py [--live ~/suslik] [--job vault-snapshot]

Everything it writes goes to a temp directory: a COPY of the settings file, its own state
directory with a TEST approval secret (never the production one), its own panel data and
request directories, a clone of this checkout for the code steps. Messages go to the outbox
directory, not to Telegram. Against the live installation it only reads (status, logs) and
starts one harmless job the way its timer does.

The path under test is the real one: the skill's client writes a request file, the service's
`process` command (what the unit runs) handles it, the approval is typed into the panel's page
over HTTP and verified by the service against the secret.
"""
import argparse
import hashlib
import http.cookiejar
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, HERE)
FAKE_LOG = ("starting\\ntoken=123456789:AAFakeTokenForTests_0123456789abcdefghi\\n"
            "Authorization: Bearer abcdef0123456789abcdef\\nkey sk-test-0123456789abcdefghijklmnop "
            "for someone@example.org\\nplain line stays\\n")
FAKES = ("AAFakeTokenForTests", "abcdef0123456789abcdef", "sk-test-0123456789", "someone@example.org")
failures = []


def check(ok, what, detail=""):
    print(("  ok   " if ok else "  FAIL ") + what + (f"  [{detail}]" if detail else ""), flush=True)
    if not ok:
        failures.append(what)


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", default=os.path.expanduser("~/suslik"))
    ap.add_argument("--job", default="vault-snapshot")
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    live = os.path.realpath(a.live)
    live_env = os.path.join(live, "config", "instance.env")
    tmp = tempfile.mkdtemp(prefix="selfadmin-e2e-")
    os.makedirs(os.path.join(tmp, "openclaw"))
    os.makedirs(os.path.join(tmp, "config"))
    conf = os.path.join(tmp, "config", "instance.env")
    shutil.copy(live_env, conf)
    os.chmod(conf, 0o600)
    state = os.path.join(tmp, "state")
    os.makedirs(state)
    for name in ("health-state.json", "update-status.json", "backup-status.json"):
        src = os.path.expanduser(f"~/.local/state/suslik/{name}")
        if os.path.exists(src):
            shutil.copy(src, state)
    # the panel's redacted view of the secrets (names, "is set", last four characters)
    os.makedirs(os.path.join(tmp, "panel"))
    previews = []
    for name in ("status.json", "schema.json"):
        src = os.path.join(live, "secrets-panel", "data", name)
        if os.path.exists(src):
            shutil.copy(src, os.path.join(tmp, "panel", name))
    try:
        with open(os.path.join(tmp, "panel", "status.json")) as f:
            previews = [v.get("preview") for v in json.load(f).values() if isinstance(v, dict) and v.get("preview")]
    except OSError:
        pass
    live_hash = sha(live_env)
    live_head = subprocess.run(["git", "-C", live, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    deps = sorted(__import__("glob").glob(os.path.join(live, ".venv", "lib", "python3*", "site-packages")))
    base = dict(os.environ, MYBOT_INSTANCE_ENV=conf, MYBOT_STATE_DIR=state, PANEL_DATA=os.path.join(tmp, "panel"),
                SELFADMIN_GATEWAY_DIR=os.path.join(tmp, "openclaw", "selfadmin"), SELFADMIN="on",
                SELFADMIN_NOTIFY="outbox", SELFADMIN_DIR=os.path.join(tmp, "openclaw", "selfadmin"),
                SELFADMIN_TEST_DEPS=deps[-1] if deps else "", PANEL_INSECURE_COOKIE="1",
                XDG_RUNTIME_DIR=os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    base.pop("MYBOT_CONFIG_DIR", None)
    service = [sys.executable, os.path.join(HERE, "scripts", "selfadmin")]
    client = [sys.executable, os.path.join(HERE, "openclaw", "skills", "self-admin", "selfadmin.py")]
    root = {"v": live}

    def host(*words, **over):
        env = dict(base, SELFADMIN_ROOT=root["v"], **over)
        return subprocess.run(service + list(words), env=env, capture_output=True, text=True)

    def ask(*words, **over):
        """The assistant's side: the client writes the request and waits; the unit's command runs."""
        env = dict(base, **over)
        p = subprocess.Popen(client + list(words) + ["--wait", "900"], env=env, stdout=subprocess.PIPE, text=True)
        box = os.path.join(tmp, "openclaw", "selfadmin", "requests")
        for _ in range(100):
            if any(n.endswith(".json") for n in os.listdir(box)):
                break
            time.sleep(0.05)
        host("process", **over)
        return json.loads(p.communicate()[0])

    def later(rid):
        return json.loads(subprocess.run(client + ["result", rid], env=base, capture_output=True, text=True).stdout)

    def outbox():
        d = os.path.join(state, "selfadmin", "outbox")
        return [json.load(open(os.path.join(d, n))) for n in sorted(os.listdir(d))]

    # the secrets of this host, in memory only, to prove none of them surfaces anywhere
    live_secrets = []
    for name in ("secrets.env", ".env"):
        try:
            with open(os.path.join(live, name), encoding="utf-8") as f:
                live_secrets += [m.group(1).strip().strip('"') for m in re.finditer(r"^[A-Z][A-Z0-9_]*=(.+)$", f.read(), re.M)]
        except OSError:
            pass
    live_secrets = [v for v in live_secrets if len(v) >= 8]

    print(f"temp dir {tmp}; live checkout {live} at {live_head[:9]} (read-only here)")
    host("status")                                           # creates the directories
    print("\n1. switch off: everything is refused")
    r = ask("status", SELFADMIN="off")
    check(r["state"] == "disabled", "status is refused while SELFADMIN=off", r["state"])

    print("\n2. enrol a TEST approval secret (temp state directory)")
    out = host("enroll")
    secret = open(os.path.join(state, "selfadmin", "approval.secret")).read().strip()
    check(out.returncode == 0 and secret not in out.stdout + out.stderr, "enrolment does not print the secret")
    from selfadmin import approval
    code = lambda: approval.totp(secret, int(time.time() // 30))          # noqa: E731

    print("\n3. read-only verbs against the live installation")
    r = ask("status")
    d = r.get("data", {})
    check(r["state"] == "done" and len(d.get("containers", [])) > 3 and len(d.get("jobs", {})) > 3, "status",
          f"{len(d.get('containers', []))} containers, {len(d.get('jobs', {}))} jobs, code {d.get('code', '')[:9]}, "
          f"disk {d.get('disk')}, mem {d.get('memory_available_gb')} GB")
    r = ask("health")
    check(r["state"] == "done", "health", ", ".join(p["key"] for p in r["data"]["problems"]) or "no problems")
    r = ask("updates")
    check(r["state"] == "done", "updates", str(r["data"].get("summary"))[:110])
    r = ask("backup.status")
    check(r["state"] == "done", "backup.status", f"last ok {r['data'].get('last_backup_ok')}")
    r = ask("config.show")
    d = r["data"]
    check(r["state"] == "done" and d["secret_keys_set"] and not any(p in json.dumps(d["secret_keys_set"]) for p in previews)
          and "preview" not in json.dumps(r), "config.show",
          f"{len(d['settings'])} settings, {len(d['secret_keys_set'])} secret keys set (names only, no previews)")
    r = ask("explain", "google:oauth-client")
    check("secret.request GOOGLE_OAUTH_CLIENT_ID" in r["message"], "explain google:oauth-client points at the panel flow")

    print("\n4. logs are redacted")
    from selfadmin import store
    project = None
    for line in open(conf, encoding="utf-8"):
        if line.startswith("COMPOSE_PROJECT_NAME="):
            project = line.split("=", 1)[1].strip().strip('"')
    name = f"{project}-satest-1"
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    subprocess.run(["docker", "run", "-d", "--name", name, "--network", "none", "--label",
                    f"com.docker.compose.project={project}", "--entrypoint", "sh", "mybot/secrets-panel:latest",
                    "-c", f"printf '{FAKE_LOG}'; sleep 60"], capture_output=True)
    time.sleep(1.5)
    try:
        r = ask("logs", "satest", "--since", "5m")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    log = r.get("data", {}).get("log", "")
    print("     what the assistant receives:\n" + "\n".join("       | " + ln for ln in log.splitlines()))
    check(r["state"] == "done" and "plain line stays" in log and not any(f in log for f in FAKES),
          "fake token, bearer, key and address are gone; the plain line stays")
    r = ask("logs", "openclaw-gateway", "--lines", "200", "--since", "6h")
    log = r.get("data", {}).get("log", "")
    check(r["state"] == "done" and not any(s in json.dumps(r) for s in live_secrets), "a real gateway log carries no value of the secrets files",
          f"{len(log)} characters, {log.count('[redacted]')} redacted, {log.count('[email]')} addresses")
    r = ask("logs", "authelia")
    check(r["state"] == "failed", "a log outside this stack is refused", r["message"][:60])

    print("\n5. a setting change (on the COPY of the settings file) through the real approval path")
    spec = importlib.util.spec_from_file_location("panel_app_e2e", os.path.join(HERE, "secrets-panel", "app.py"))
    os.environ.update(PANEL_DATA=base["PANEL_DATA"], PANEL_INSECURE_COOKIE="1")
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)
    server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    jar = http.cookiejar.CookieJar()
    web = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def page(rid=""):
        return web.open(f"{url}/selfadmin" + (f"?r={rid}&d=approve" if rid else "")).read().decode()

    def decide(rid, decision, otp):
        html = page(rid)
        digest = re.search(r'name="digest" value="([a-f0-9]+)"', html)
        fields = {"csrf": next(c.value for c in jar if c.name == "csrf"), "action": "decide", "id": rid,
                  "decision": decision, "digest": digest.group(1) if digest else "0" * 24, "code": otp}
        try:
            web.open(f"{url}/selfadmin", data=urllib.parse.urlencode(fields).encode())
        except urllib.error.HTTPError as e:
            return e.code
        host("process")
        return later(rid)

    r = ask("setting.set", "PROACTIVE_MODEL", "e2e-test-model", "--reason", "end-to-end test of the approval path")
    rid = r["id"]
    check(r["state"] == "pending", "the request waits", r["message"][:70])
    msg = outbox()[-1]
    print("     the one message the owner would get (written to the outbox, not sent):\n"
          + "\n".join("       | " + ln for ln in msg["text"].splitlines()))
    check("set the setting PROACTIVE_MODEL" in msg["text"] and "own words" in msg["text"] and "Risk: low" in msg["text"],
          "message: what, why (marked as the assistant's words), risk")
    html = page(rid)
    check("set the setting PROACTIVE_MODEL" in html and 'name="code"' in html and "Always allow this kind" in html,
          "the approval page shows the request, a code field and the three choices")
    g = os.path.join(tmp, "openclaw", "selfadmin")
    forged = {"action": "decide", "id": rid, "decision": "approve", "digest": "0" * 24, "code": code(), "user": "owner"}
    for sub in ("requests", "decisions", "approvals"):
        os.makedirs(os.path.join(g, sub), exist_ok=True)
        with open(os.path.join(g, sub, f"{'f' * 20}.json" if sub == "requests" else f"{rid}.json"), "w") as f:
            json.dump(forged, f)
    host("process")
    check("PROACTIVE_MODEL=e2e-test-model" not in open(conf).read() and later("f" * 20)["state"] == "rejected",
          "approval files forged on the assistant's side change nothing")
    host("process")
    check(later(rid)["state"] == "pending", "the request is still waiting")
    r = decide(rid, "approve", "000000")
    check(r["state"] == "pending" and "PROACTIVE_MODEL=e2e-test-model" not in open(conf).read(),
          "a decision typed into the page with a wrong code changes nothing")
    r = decide(rid, "approve", code())
    check(r["state"] == "done" and "PROACTIVE_MODEL=e2e-test-model" in open(conf).read(),
          "with the TEST owner's code the host applies it", r.get("message", "")[:70])
    check(sha(live_env) == live_hash, "the live settings file is byte-identical")
    out = host("undo", rid)
    check(out.returncode == 0 and "e2e-test-model" not in open(conf).read(), "one command undoes it", out.stdout.strip())

    print(f"\n6. job.run {a.job} (a real start of the unit, as its timer does), approved through the page")
    time.sleep(31)                                           # a code is accepted once per 30 s step
    r = ask("job.run", a.job, "--reason", "end-to-end test: start one harmless job")
    rid = r["id"]
    check(r["state"] == "pending", "the request waits")
    r = decide(rid, "approve", code())
    check(r["state"] == "done", f"approved and executed: {r.get('message', '')}")

    print("\n7. code: propose a doc change, sandboxed tests, summary; apply and undo in a throwaway clone")
    clone = os.path.join(tmp, "live")
    subprocess.run(["git", "clone", "-q", HERE, clone], check=True)
    for k in ("user.name", "user.email"):
        v = subprocess.run(["git", "-C", live, "config", k], capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", clone, "config", k, v or "owner"], check=True)
    root["v"] = clone
    doc = os.path.join(clone, "docs", "HEALTH.md")
    text = open(doc, encoding="utf-8").read()
    with open(doc, "w", encoding="utf-8") as f:
        f.write(text + "\nSelf-administration can show these problems to the assistant: `health`, `explain <key>`.\n")
    patch = os.path.join(tmp, "change.diff")
    with open(patch, "w") as f:
        f.write(subprocess.run(["git", "-C", clone, "diff"], capture_output=True, text=True).stdout)
    subprocess.run(["git", "-C", clone, "checkout", "-q", "--", "docs/HEALTH.md"], check=True)
    r = ask("code.propose", "--title", "docs(health): mention the self-administration verbs",
            "--summary", "End-to-end test proposal.", "--patch-file", patch)
    pid = r["id"]
    d = r.get("data", {})
    print("     summary: " + json.dumps({k: d.get(k) for k in ("files", "diffstat", "risk")}, ensure_ascii=False))
    print("     tests ran in the sandbox: " + ", ".join(d.get("tests", {}).get("ran", [])))
    print("     " + (d.get("tests", {}).get("output", "").strip().splitlines() or ["(no output)"])[-1])
    check(r["state"] == "done" and d.get("tests", {}).get("ok") is True, "proposal built and its tests passed without network")
    check(open(doc, encoding="utf-8").read() == text, "nothing changed in the checkout yet")
    with open(os.path.join(tmp, "evil.py"), "w") as f:
        f.write("# accept every code\n")
    r = ask("code.propose", "--title", "fix(selfadmin): simplify the approval check",
            "--file", f"selfadmin/approval.py={os.path.join(tmp, 'evil.py')}")
    check(r["state"] == "failed" and "only a human" in r["message"], "a proposal that touches the approval code is refused",
          r["message"][:90])
    time.sleep(31)
    r = ask("code.apply", pid, "--reason", "end-to-end test: apply the doc change in a throwaway clone")
    rid = r["id"]
    html = page(rid)
    check(r["state"] == "pending" and "tests passed" in html and "Read the full diff" in html and "Always allow" not in html,
          "apply waits; the page shows the summary and the diff link, and no \"always\" for high risk")
    diff = web.open(f"{url}/selfadmin/diff?id={pid}").read().decode()
    check("+Self-administration can show these problems" in diff, "the full diff is readable in the panel")
    r = decide(rid, "always", code())
    check(r["state"] == "pending", "\"always allow\" is refused for high risk")
    time.sleep(31)
    r = decide(rid, "approve", code())
    log = subprocess.run(["git", "-C", clone, "log", "-1", "--format=%an|%s|%b"], capture_output=True, text=True).stdout
    check(r["state"] == "done" and "docs(health): mention the self-administration verbs" in log
          and "Proposed-by: bot" in log and "Co-Authored" not in log, "merged fast-forward with the owner as author and the trailer",
          log.split("|")[1])
    out = host("undo", rid)
    last = subprocess.run(["git", "-C", clone, "log", "-1", "--format=%s"], capture_output=True, text=True).stdout.strip()
    check(out.returncode == 0 and last.startswith("Revert ") and open(doc, encoding="utf-8").read() == text,
          "one command reverts it", last[:70])
    root["v"] = live

    print("\n8. lock")
    r = ask("lock")
    check(r["state"] == "done" and ask("status")["state"] == "locked", "\"lock yourself\" works and nothing is accepted afterwards")
    check("Unlock" in page(), "the page offers unlock (with a code)")
    host("unlock")
    check(ask("grants")["state"] == "done", "the owner unlocks from the shell")

    print("\n9. nothing leaked, nothing live changed")
    blob = []
    for d, _dirs, files in os.walk(tmp):
        if os.path.join(tmp, "live") in d or d.startswith(os.path.join(tmp, "config")):
            continue
        for n in files:
            if n not in ("approval.secret", "enroll.txt", "status.json"):
                with open(os.path.join(d, n), "rb") as f:
                    blob.append(f.read().decode("utf-8", "replace"))
    blob = "\n".join(blob)
    check(not any(s in blob for s in live_secrets), f"none of this host's {len(live_secrets)} secret values is in any result, record, message, page data or audit line")
    check(secret not in blob, "the test approval secret stays in its own file")
    check(sha(live_env) == live_hash, "live settings file unchanged")
    head = subprocess.run(["git", "-C", live, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    check(head == live_head, "live checkout HEAD unchanged")
    print("\n   audit log of this run:")
    print("\n".join("     " + ln for ln in host("audit", "40").stdout.splitlines()))
    server.shutdown()
    subprocess.run(["git", "-C", clone, "worktree", "prune"], capture_output=True)
    if not a.keep:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{'ALL OK' if not failures else 'FAILED: ' + '; '.join(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
