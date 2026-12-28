# SPDX-License-Identifier: AGPL-3.0-only
"""Add-ons made from chat (docs/modules/connectors.md "Add-ons"; scripts/addons.py, connectors/engine/addon.py, the
registry's proposals and the orchestrator's runs): the description's rules, the proof before approval, the readers
(Slack: read methods only; a vault folder: no links), the writers (no link followed, Add-ons/<folder>/, his edits kept,
what Obsidian would run defused, links in messages removed), the schedule, rollback, pause and remove, and the two
example add-ons end to end through the orchestrator. No Docker: a fake daemon plays each container by running the
engine itself, with the container's paths mapped to the run's directories (the real sandbox: test_cx_sandbox_live)."""
import copy
import datetime as dt
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import addons  # noqa: E402
import connectors_registry as R  # noqa: E402
import connectors_run as orch  # noqa: E402
from connectors.engine import addon as engine_addon  # noqa: E402
from connectors.engine import definition  # noqa: E402

CATALOG = os.path.join(ROOT, "connectors", "catalog")
EXAMPLES = Path(ROOT, "connectors", "examples", "addons")


def example(name: str) -> tuple[str, dict]:
    d = EXAMPLES / name
    files = {"addon.py": (d / "addon.py").read_text(), "addon_test.py": (d / "addon_test.py").read_text()}
    for s in sorted((d / "samples").iterdir()):
        files[f"samples/{s.name}"] = s.read_text()
    return (d / "definition.json").read_text(), files


def plain(**addon) -> dict:
    return {"id": "my-thing", "version": 1, "title": "Thing", "blurb": "A thing that does one thing well.",
            "addon": {"schedule": {"at": "03:00"}, "outputs": [{"vault": {"folder": "Things"}}], **addon}}


def reasons(d: dict) -> list[str]:
    try:
        definition.load(json.dumps(d), custom=True)
    except definition.Invalid as e:
        return e.reasons
    return []


# ── a container played by running the engine ─────────────────────────────────────────────────────
class EngineDocker:
    """A fake daemon whose containers are the engine itself, run as a process with the body's binds mapped."""

    def __init__(self, hook=None):
        self.created, self.secrets, self.removed = [], [], []
        self.hook = hook

    def leftovers(self):
        return []

    def create(self, name, body):
        self.created.append((name, copy.deepcopy(body)))
        return "c" + str(len(self.created))

    def run_to_end(self, cid, line, deadline):
        body = self.created[-1][1]
        self.secrets.append(line)
        if self.hook:
            self.hook(body)
        binds = {}
        for b in body["HostConfig"]["Binds"]:
            src, target, _ = b.split(":")
            binds[target] = src
        if body["Cmd"][:3] != ["python3", "-m", "connectors.engine.run"]:
            return False, 0                                   # the cleanup container: nothing to play
        cmd = [sys.executable, "-m", "connectors.engine.run"]
        for a in body["Cmd"][3:]:
            cmd.append(binds.get(a, a))
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": ROOT, "HTTPS_PROXY": "http://cx-egress:3128",
               "PYTHONDONTWRITEBYTECODE": "1"}
        r = subprocess.run(cmd, input=line, cwd=ROOT, env=env, capture_output=True, timeout=120)
        return False, r.returncode

    def inspect_state(self, cid):
        return {}

    def remove(self, cid):
        self.removed.append(cid)


class Control:
    def __init__(self):
        self.calls = []

    def grant(self, token, domains, ttl):
        self.calls.append(("grant", list(domains)))

    def revoke(self, token):
        self.calls.append(("revoke",))

    def log(self, token):
        return []


class FakeSlack:
    """Slack's Web API for the reader: two channels, one DM, a thread; records every method called."""

    def __init__(self, messages=None):
        self.called = []
        day = dt.datetime(2026, 12, 6, 9, 15, tzinfo=dt.timezone.utc).timestamp()
        self.history = messages or {
            "C1": [{"ts": f"{day:.6f}", "user": "U1", "text": "Boat inspection at 11.", "reply_count": 1, "thread_ts": f"{day:.6f}"},
                   {"ts": f"{day + 3600:.6f}", "user": "U2", "text": "Thanks."}],
            "C2": [{"ts": f"{day - 86400:.6f}", "user": "U2", "text": "Lake house keys?"}],
            "D1": [{"ts": f"{day + 60:.6f}", "user": "U1", "text": "Note to self."}],
        }

    def __call__(self, method, params, token):
        self.called.append(method)
        assert token == "xoxp-demo-token"
        if method == "auth.test":
            return {"ok": True, "team": "Demo Team"}
        if method == "conversations.list":
            return {"ok": True, "channels": [{"id": "C1", "name": "general", "is_member": True},
                                             {"id": "C2", "name": "boats", "is_member": True, "is_private": True},
                                             {"id": "C9", "name": "not-mine", "is_member": False},
                                             {"id": "D1", "is_im": True, "user": "U1"}]}
        if method == "conversations.history":
            oldest = float(params["oldest"])
            return {"ok": True, "messages": [m for m in self.history.get(params["channel"], []) if float(m["ts"]) >= oldest]}
        if method == "conversations.replies":
            first = next(m for m in self.history[params["channel"]] if m["ts"] == params["ts"])
            return {"ok": True, "messages": [first, {"ts": f"{float(first['ts']) + 30:.6f}", "user": "U2",
                                                     "text": "On my way.", "thread_ts": first["ts"]}]}
        if method == "users.info":
            return {"ok": True, "user": {"profile": {"display_name": {"U1": "Alex Example", "U2": "Bella Fictional"}[params["user"]]}}}
        raise AssertionError(method)


@pytest.fixture
def parts(tmp_path, monkeypatch):
    state = tmp_path / "state"
    root = state / "connectors"
    root.mkdir(parents=True)
    (state / "slack").mkdir()
    (state / "slack" / "demo.token").write_text("xoxp-demo-token\n")
    vault = tmp_path / "vault"
    vault.mkdir()
    key = tmp_path / "vault.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    paths = orch.Paths(root=str(root), engine=os.path.join(ROOT, "connectors/engine"),
                       schema=os.path.join(ROOT, "connectors/schema.json"), catalog=CATALOG, key=str(key),
                       secrets_env=str(tmp_path / "secrets.env"), control="/nonexistent", docker_host="tcp://127.0.0.1:1",
                       setting_dirs={"VAULT_HOST_DIR": str(vault)})
    docker, control, slack = EngineDocker(), Control(), FakeSlack()
    env = orch.Env(paths, docker=docker, control=control, paused=lambda s: False,
                   slack=addons.Slack(call=slack, pace=0))
    proved = []
    reg = R.Registry(str(root), CATALOG, env=env, launch=lambda cid: None, cleaner=lambda cid: None,
                     prover=proved.append)
    return type("P", (), {"reg": reg, "root": root, "env": env, "docker": docker, "control": control, "vault": vault,
                          "slack": slack, "proved": proved, "paths": paths, "state": state})


def propose_and_prove(p, name="slack-backup", text=None, files=None):
    t, f = example(name)
    got = p.reg.propose(text or t, None, "assistant", files or f)
    assert got["proof"] == "checking" and p.proved[-1] == got["id"]
    proof = p.reg.prove(got["id"])
    return got, proof


def install(p, name="slack-backup"):
    got, proof = propose_and_prove(p, name)
    assert proof["state"] == "passed", proof
    p.reg.approve(got["id"], got["digest"])
    return json.loads(example(name)[0])["id"]


# ── the description ──────────────────────────────────────────────────────────────────────────────
def test_both_examples_are_valid_add_ons():
    for name in ("slack-backup", "bank-mail"):
        d = definition.load(example(name)[0], custom=True)
        assert definition.facets(d) == ["addon"] and addons.is_addon(d)


@pytest.mark.parametrize("change, reason", [
    (lambda d: d["addon"].update(schedule={"at": "03:00", "every": "6h"}), "exactly one of at, every or after"),
    (lambda d: d["addon"].update(schedule={"every": "5m"}), "between 30m and 7d"),
    (lambda d: d["addon"].update(schedule={"after": "backup"}), "is for a recipe"),
    (lambda d: d["addon"].update(inputs=[{"vault": {"folder": "Things"}}]), "writes into the vault folder it reads"),
    (lambda d: d["addon"].update(inputs=[{"slack": {"workspaces": ["demo"]}}]) or d.update(domains=["api.example.com"]),
     "domains has no place beside addon.inputs"),
    (lambda d: d.update(auth=[{"kind": "token", "label": "Key", "header": "Authorization", "format": "Bearer {token}",
                               "field": {"label": "Key"}}]), "names no host to send it to"),
    (lambda d: d.update(fetch=[{"id": "x", "url": "https://api.example.com/x", "every": "1d"}]), "fetch has no place beside addon"),
    (lambda d: d["addon"].update(outputs=[{"vault": {"folder": "A"}}, {"vault": {"folder": "B"}}]), "same kind of place twice"),
    (lambda d: d["addon"].update(outputs=[{"backupCopy": {}}]), "backup-copy recipe's"),
    (lambda d: d["addon"].update(recipe="backup-copy", outputs=[{"backupCopy": {}}]), "after: backup"),
])
def test_the_rules_the_schema_cannot_say(change, reason):
    d = plain()
    change(d)
    assert any(reason in r for r in reasons(d)), reasons(d)


def test_a_workspace_is_named_never_all():
    d = plain(inputs=[{"slack": {"workspaces": ["*"]}}])
    assert reasons(d)


def test_add_ons_are_the_owners_own_only():
    d = plain()
    d["id"] = "thing"
    with pytest.raises(definition.Invalid) as e:
        definition.load(json.dumps(d), custom=False)
    assert any("addon is for the owner's own" in r for r in e.value.reasons)


def test_the_digest_covers_the_files_and_is_unchanged_without_them():
    text, files = example("slack-backup")
    a = definition.digest(text, None, files)
    assert a != definition.digest(text, None)
    assert definition.digest(text, None, None) == definition.digest(text, None, {})
    changed = dict(files, **{"samples/slack.json": files["samples/slack.json"].replace("Boat", "Bus")})
    assert definition.digest(text, None, changed) != a


# ── proposing and the proof ──────────────────────────────────────────────────────────────────────
def test_a_proposal_is_proven_in_its_own_sandbox_with_no_network(parts):
    got, proof = propose_and_prove(parts)
    assert proof["state"] == "passed"
    assert proof["tests"]["passed"] == 5 and proof["tests"]["failed"] == 0
    assert proof["dryRun"]["files"][0].startswith("Add-ons/Slack/Demo Team/")
    assert proof["dryRun"]["did"] == "Saved 5 Slack messages from 2 channels."
    name, body = parts.docker.created[0]
    assert body["Labels"][orch.CONNECTOR_LABEL] == "proof-" + got["id"]
    assert "--proof" in body["Cmd"] and parts.docker.secrets[0] == b"\n"
    assert not any(c[0] == "grant" for c in parts.control.calls)     # no grant at all: it reaches nothing
    assert not (parts.root / ("proof-" + got["id"])).exists()           # its place is gone afterwards
    assert not (parts.root / "my-slack-backup").exists()               # nothing installed by a proof


def test_the_sheet_shows_reads_writes_when_reach_tests_and_code(parts):
    got, _ = propose_and_prove(parts)
    sheet = parts.reg.proposal(got["id"])["addon"]
    assert sheet["when"] == "Every day at 03:00"
    assert "demo" in sheet["reads"][0] and "never gets your Slack sign-in" in sheet["reads"][0]
    assert sheet["writes"][0].startswith("Notes in your vault folder Add-ons/Slack/")
    assert sheet["reach"] == ["Nothing on the internet."] and sheet["gets"] == ["No keys or passwords."]
    assert sheet["proof"]["state"] == "passed" and "def run(ctx)" in sheet["code"]
    assert "slack.json" in sheet["samples"]
    assert parts.reg.proposals()[0]["kind"] == "addon"


def test_approval_waits_for_a_passed_proof_of_exactly_what_is_proposed(parts):
    text, files = example("slack-backup")
    got = parts.reg.propose(text, None, "assistant", files)
    with pytest.raises(R.Refused) as e:
        parts.reg.approve(got["id"], got["digest"])
    assert e.value.code == "not_proven"
    parts.reg.prove(got["id"])
    changed = dict(files, **{"addon.py": files["addon.py"] + "\n# changed\n"})
    again = parts.reg.propose(text, None, "assistant", changed)           # the same proposal, changed
    assert again["id"] == got["id"] and again["digest"] != got["digest"]
    with pytest.raises(R.Stale):
        parts.reg.approve(got["id"], got["digest"])
    with pytest.raises(R.Refused) as e:
        parts.reg.approve(again["id"], again["digest"])
    assert e.value.code == "not_proven"


def test_a_passed_proof_counts_only_for_the_digest_it_was_made_for(parts):
    text, files = example("slack-backup")
    old = parts.reg.propose(text, None, "assistant", files)
    proof = parts.reg.prove(old["id"])
    changed = dict(files, **{"addon.py": files["addon.py"] + "\n# changed\n"})
    new = parts.reg.propose(text, None, "assistant", changed)
    path = parts.root / ".proposals" / f"{new['id']}.json"
    rec = json.loads(path.read_text())
    rec["proof"] = proof                                   # a passed proof, but of what was proposed before
    path.write_text(json.dumps(rec))
    with pytest.raises(R.Refused) as e:
        parts.reg.approve(new["id"], new["digest"])
    assert e.value.code == "not_proven"


def test_a_failing_test_fails_the_proof_and_says_why(parts):
    text, files = example("slack-backup")
    files["addon_test.py"] += "\n\ndef test_wrong(ctx):\n    assert 1 == 2, 'one is not two'\n"
    got = parts.reg.propose(text, None, "assistant", files)
    proof = parts.reg.prove(got["id"])
    assert proof["state"] == "failed" and "test_wrong failed: AssertionError: one is not two" in proof["tests"]["failure"]
    with pytest.raises(R.Refused):
        parts.reg.approve(got["id"], got["digest"])


@pytest.mark.parametrize("files, why", [
    ({"addon.py": "def run(ctx):\n    pass\n"}, "comes with addon_test.py"),
    ({"addon.py": "x" * (33 * 1024), "addon_test.py": "def test_a(ctx):\n    pass\n"}, "over 32 KB"),
    ({"addon.py": "def run(ctx:\n", "addon_test.py": "def test_a(ctx):\n    pass\n"}, "not valid Python"),
    ({"addon.py": "def run(ctx):\n    pass\n", "addon_test.py": "def test_a(ctx):\n    pass\n", "evil.sh": "x"}, "not a file an add-on has"),
    ({"addon.py": "def run(ctx):\n    pass\n", "addon_test.py": "def test_a(ctx):\n    pass\n"}, "samples/slack.json"),
])
def test_files_that_are_refused(parts, files, why):
    text, _ = example("slack-backup")
    with pytest.raises(R.Refused) as e:
        parts.reg.propose(text, None, "assistant", files)
    assert why in str(e.value)


def test_a_script_with_a_word_list_is_refused(parts):
    text, files = example("slack-backup")
    files["addon.py"] += '\nSKIP = ["spam", "junk", "promo", "offer", "deal"]\n'
    with pytest.raises(R.Refused):
        parts.reg.propose(text, None, "assistant", files)


# ── a run, end to end ────────────────────────────────────────────────────────────────────────────
def test_slack_backup_runs_end_to_end_and_is_incremental(parts):
    cid = install(parts)
    r = orch.run(cid, reason="test", env=parts.env)
    assert r.state == "ok"
    base = parts.vault / "Add-ons" / "Slack" / "Demo Team"
    assert sorted(str(p.relative_to(base)) for p in base.rglob("*.md")) == [
        "Alex Example/2026-12-06.md", "boats/2026-12-05.md", "general/2026-12-06.md"]
    text = (base / "general" / "2026-12-06.md").read_text()
    assert "**2026-12-06 09:15 · Alex Example**" in text and "On my way." in text
    run = addons.runs(str(parts.root / cid))[0]
    assert run["ok"] and run["did"] == "Saved 5 Slack messages from 3 channels."
    assert set(parts.slack.called) <= set(addons.SLACK_METHODS)
    body = parts.docker.created[-1][1]
    assert any(b.endswith(":/in:ro") for b in body["HostConfig"]["Binds"]) and parts.docker.secrets[-1] == b"\n"
    assert not any(c[0] == "grant" for c in parts.control.calls)     # it names no host: no egress grant at all
    # nothing new: the next run hands over only the days with something new
    parts.slack.history["C1"].append({"ts": f"{float(parts.slack.history['C1'][-1]['ts']) + 60:.6f}", "user": "U1",
                                      "text": "One more."})
    r = orch.run(cid, reason="test", env=parts.env)
    assert addons.runs(str(parts.root / cid))[0]["did"] == "Saved 4 Slack messages from 1 channel."
    assert "One more." in (base / "general" / "2026-12-06.md").read_text()


def test_a_note_he_edited_is_kept(parts):
    cid = install(parts)
    orch.run(cid, reason="test", env=parts.env)
    note = parts.vault / "Add-ons" / "Slack" / "Demo Team" / "general" / "2026-12-06.md"
    note.write_text("my own words\n")
    parts.slack.history["C1"].append({"ts": f"{float(parts.slack.history['C1'][-1]['ts']) + 60:.6f}", "user": "U1", "text": "x"})
    orch.run(cid, reason="test", env=parts.env)
    assert note.read_text() == "my own words\n"
    assert "you changed were left as you made them" in addons.runs(str(parts.root / cid))[0]["did"]


def test_the_size_limit_counts_each_note_once(tmp_path, monkeypatch):
    monkeypatch.setattr(addons, "TOTAL_MAX", 100)
    defn = {"id": "my-notes", "addon": {"outputs": [{"vault": {"folder": "Notes"}}]}}

    def write(notes):
        return addons.write_notes("my-notes", defn, str(tmp_path / "base"), str(tmp_path / "vault"), notes)
    for day in range(5):                                      # the same note, new every day: 60 bytes, not 300
        assert write({"a.md": bytes([65 + day]) * 60})["wrote"] == 1
    assert write({"b.md": b"b" * 40})["wrote"] == 1
    with pytest.raises(addons.Refused, match="would pass"):
        write({"c.md": b"c"})


def test_bank_mail_copies_only_the_banks_notes(parts):
    gmail = parts.vault / "Gmail"
    for rel, text in json.loads(example("bank-mail")[1]["samples/vault.json"]).items():
        (gmail / rel).parent.mkdir(parents=True, exist_ok=True)
        (gmail / rel).write_text(text)
    cid = install(parts, "bank-mail")
    assert orch.run(cid, reason="test", env=parts.env).state == "ok"
    got = sorted(str(p.relative_to(parts.vault)) for p in (parts.vault / "Add-ons" / "Bank").rglob("*.md"))
    assert got == ["Add-ons/Bank/personal/Example Bank/Example Bank (2026).md",
                   "Add-ons/Bank/personal/Threads/2026/Your statement is ready.md"]
    assert addons.runs(str(parts.root / cid))[0]["did"] == "Kept 2 email notes from your bank in Bank."


def test_a_pause_during_a_run_writes_nothing(parts):
    cid = install(parts)
    parts.docker.hook = lambda body: os.unlink(parts.root / cid / "on")
    assert orch.run(cid, reason="test", env=parts.env).state == "failed"
    assert not (parts.vault / "Add-ons").exists()
    assert "paused while it ran" in addons.runs(str(parts.root / cid))[0]["why"]


def test_a_failed_run_reads_the_same_days_again(parts):
    cid = install(parts)
    parts.docker.hook = lambda body: (_ for _ in ()).throw(RuntimeError("daemon gone"))
    orch.run(cid, reason="test", env=parts.env)
    assert not (parts.root / cid / "trusted" / "slack-cursors.json").exists()
    parts.docker.hook = None
    orch.run(cid, reason="test", env=parts.env)
    assert addons.runs(str(parts.root / cid))[0]["did"].startswith("Saved 5 ")


def test_an_unlinked_workspace_fails_in_plain_words(parts):
    cid = install(parts)
    os.unlink(parts.state / "slack" / "demo.token")
    orch.run(cid, reason="test", env=parts.env)
    assert addons.runs(str(parts.root / cid))[0]["why"] == \
        "Slack workspace demo isn't linked: link it in Connections ▸ Slack."
    row = next(c for c in parts.reg.view()["connectors"] if c["id"] == cid)
    assert row["state"] == "failed" and row["addon"]["lastRun"]["ok"] is False


def test_the_row_shows_last_and_next_run(parts):
    cid = install(parts)
    orch.run(cid, reason="test", env=parts.env)
    row = next(c for c in parts.reg.view()["connectors"] if c["id"] == cid)
    a = row["addon"]
    assert row["state"] == "connected" and row["detail"].startswith("Saved 5 Slack messages")
    assert a["schedule"] == "Every day at 03:00" and a["nextRun"] and a["lastRun"]["ok"]
    assert a["folder"] == "Add-ons/Slack" and a["tests"] == 5 and a["previous"] is None


# ── the readers ──────────────────────────────────────────────────────────────────────────────────
def test_the_slack_reader_calls_read_methods_only():
    assert all(m.split(".")[1] in ("test", "list", "history", "replies", "info") for m in addons.SLACK_METHODS)
    s = addons.Slack(call=lambda *a: {"ok": True}, pace=0)
    for m in ("chat.postMessage", "chat.delete", "files.upload", "conversations.invite"):
        with pytest.raises(addons.Refused):
            s.call(m, {}, "t")


def test_a_revoked_slack_sign_in_says_link_it_again():
    s = addons.Slack(call=lambda *a: {"ok": False, "error": "token_revoked"}, pace=0)
    with pytest.raises(addons.Refused) as e:
        s.call("auth.test", {}, "t")
    assert "link it again" in e.value.sentence


def test_the_vault_reader_takes_plain_notes_only(tmp_path):
    v = tmp_path / "vault"
    (v / "Gmail" / "a").mkdir(parents=True)
    (v / "Gmail" / "a" / "one.md").write_text("one")
    (v / "Gmail" / ".hidden.md").write_text("no")
    (v / "Gmail" / "pic.png").write_bytes(b"no")
    (tmp_path / "secret.md").write_text("server secret")
    os.symlink(tmp_path / "secret.md", v / "Gmail" / "link.md")
    os.symlink(tmp_path, v / "Gmail" / "linkdir")
    assert addons.read_vault(str(v), "Gmail") == {"a/one.md": "one"}
    with pytest.raises(addons.Refused):
        addons.read_vault(str(v), "../etc")


# ── the writers ──────────────────────────────────────────────────────────────────────────────────
def test_the_walk_of_out_follows_no_link(tmp_path):
    d = tmp_path / "addon"
    d.mkdir()
    (d / "ok.md").write_text("ok")
    assert addons.walk_out(str(d)) == {"ok.md": b"ok"}
    (tmp_path / "key").write_text("sealed")
    os.symlink(tmp_path / "key", d / "key.md")
    with pytest.raises(addons.Refused):
        addons.walk_out(str(d))
    os.unlink(d / "key.md")
    os.link(tmp_path / "key", d / "hard.md")
    with pytest.raises(addons.Refused):
        addons.walk_out(str(d))
    os.unlink(d / "hard.md")
    os.symlink(tmp_path, d / "sub")
    with pytest.raises(addons.Refused):
        addons.walk_out(str(d))


def test_paths_a_step_may_write():
    ok = ["a.md", "Demo Team/general/2026-12-06.md", "x.txt", "data/widget.json"]
    bad = ["/abs.md", "../up.md", "a/../b.md", ".hidden.md", "a/.h/b.md", "a.sh", "a\\b.md", "a//b.md", ".md",
           "a/b/c/d/e/f/g.md", "a:b.md"]
    assert all(engine_addon.clean_path(p) for p in ok)
    assert not any(engine_addon.clean_path(p) for p in bad)


def writes(parts, code: str, check: str = "assert ctx.written or ctx.said") -> tuple[dict, dict]:
    """A small add-on with that body of run(ctx), proposed and proven: (the proposal, its proof)."""
    files = {"addon.py": f"import json\n\ndef run(ctx):\n    {code}\n",
             "addon_test.py": f"import addon\n\ndef test_it(ctx):\n    addon.run(ctx)\n    {check}\n"}
    got = parts.reg.propose(json.dumps(plain()), None, "assistant", files)
    return got, parts.reg.prove(got["id"])


def test_data_for_a_widget_is_written_as_it_is_and_owned_like_a_note(parts):
    data = {"code": "```dataviewjs", "tag": "<%", "n": 7980}
    got, proof = writes(parts, f"ctx.write('a.json', json.dumps({data!r})); ctx.write('b.md', 'A note.')")
    assert proof["state"] == "passed", proof
    assert proof["dryRun"]["sample"] == "A note."      # the sheet shows the note, not the data
    parts.reg.approve(got["id"], got["digest"])
    orch.run("my-thing", reason="test", env=parts.env)
    p = parts.vault / "Add-ons" / "Things" / "a.json"
    assert json.loads(p.read_text()) == data
    p.write_text('{"mine": true}')
    orch.run("my-thing", reason="test", env=parts.env)
    assert json.loads(p.read_text()) == {"mine": True}                                # his edit stays, as with a note
    assert "1 note you changed" in addons.runs(str(parts.root / "my-thing"))[0]["did"]


def test_a_json_file_that_is_not_json_is_refused_on_both_sides(parts):
    for text in ("{", "NaN", '{"a": Infinity}', "[" * 100_000):
        assert engine_addon.broken_json("a.JSON", text) and not engine_addon.broken_json("a.md", text)
    _, proof = writes(parts, "ctx.write('a.json', '{')")
    assert proof["state"] == "failed" and "not JSON" in proof["tests"]["failure"]
    with pytest.raises(addons.Refused, match="not JSON"):
        addons.write_notes("my-thing", plain(), str(parts.root), str(parts.vault), {"a.json": b"{", "b.md": b"x"})
    assert not (parts.vault / "Add-ons").exists()


def test_vault_search_and_the_vault_input_take_no_json(tmp_path):
    (tmp_path / "Notes").mkdir()
    (tmp_path / "Notes" / "a.json").write_text("{}")
    assert addons.read_vault(str(tmp_path), "Notes") == {}
    assert "endsWith('.md')) continue;" in Path(ROOT, "suslik", "src", "notes.js").read_text()


# ── why something failed ─────────────────────────────────────────────────────────────────────────
def test_a_reason_names_what_failed_without_paths_or_keys():
    assert addons.reason(PermissionError(13, "Permission denied", "/srv/box/state/x")) == \
        "PermissionError: [Errno 13] Permission denied: '(a path)'"
    assert addons.reason(RuntimeError(f"HTTP 500 with {'k9' * 20}\nat https://api.example.com/v1/x")) == \
        "RuntimeError: HTTP 500 with … at https://api.example.com/v1/x"
    assert addons.reason(KeyError()) == "KeyError"


def test_a_proof_that_could_not_run_says_why_and_logs_it(parts, capsys):
    def broken(name, body):
        raise RuntimeError("the sandbox could not be created (500) no space left on /var/lib/docker/overlay2")
    parts.docker.create = broken
    _, proof = propose_and_prove(parts)
    why = "RuntimeError: the sandbox could not be created (500) no space left on (a path)"
    assert proof["state"] == "failed" and proof["tests"]["failure"] == f"The tests could not be run here just now: {why}"
    assert why in capsys.readouterr().err


@pytest.mark.parametrize("ended, state, why", [
    ((True, None), {}, "took longer than ten minutes and was stopped."),
    ((False, 137), {"OOMKilled": True}, "more memory than it is allowed and was stopped (exit code 137)."),
    ((False, 2), {}, "stopped unexpectedly (exit code 2)."),
    ((False, None), {}, "the run stopped unexpectedly."),
])
def test_tests_that_did_not_finish_say_what_stopped_them(parts, capsys, ended, state, why):
    parts.docker.run_to_end = lambda *a: ended
    parts.docker.inspect_state = lambda cid: state
    _, proof = propose_and_prove(parts)
    assert proof["tests"]["failure"].endswith(why) and why in capsys.readouterr().err


def test_a_passed_proof_is_not_lost_to_a_failed_cleanup(parts, monkeypatch, capsys):
    def broken(cid, env):
        raise RuntimeError("the sandbox could not be created (500)")
    monkeypatch.setattr(orch, "_clean_dir_in_sandbox", broken)
    _, proof = propose_and_prove(parts)
    assert proof["state"] == "passed" and "was not emptied: RuntimeError" in capsys.readouterr().err


def test_a_proof_cut_off_by_a_restart_does_not_say_checking_for_ever(parts):
    text, files = example("slack-backup")
    got = parts.reg.propose(text, None, "assistant", files)
    assert parts.reg.proposal(got["id"])["addon"]["proof"]["state"] == "checking"
    now = parts.reg.clock()
    parts.reg.clock = lambda: now + R.PROOF_MAX_S + 5
    proof = parts.reg.proposal(got["id"])["addon"]["proof"]
    assert proof["state"] == "failed" and "cut off" in proof["tests"]["failure"]


def test_the_trial_says_the_error_and_a_run_only_its_class_and_line(parts):
    _, proof = writes(parts, "raise ValueError('row 7 of 9')", "pass")
    assert "test_it failed: ValueError: row 7 of 9 (addon.py line 4)" == proof["tests"]["failure"]
    assert proof["dryRun"]["why"] == "the add-on stopped on an unexpected ValueError: row 7 of 9 (addon.py line 4)."
    got, proof = writes(parts, "ctx.did('ok')")
    parts.reg.approve(got["id"], got["digest"])
    (parts.root / "my-thing" / "addon.py").write_text("def run(ctx):\n    raise ValueError('his own words')\n")
    orch.run("my-thing", reason="test", env=parts.env)
    assert addons.runs(str(parts.root / "my-thing"))[0]["why"] == "The add-on stopped on an unexpected ValueError (addon.py line 2)."


@pytest.mark.parametrize("where", ["leftovers", "create"])
def test_a_run_that_could_not_start_is_recorded_with_its_reason(parts, capsys, where):
    cid = install(parts)

    def broken(*a):
        raise RuntimeError("the daemon at /var/run/x.sock said no")
    monkey = getattr(parts.docker, where)
    setattr(parts.docker, where, broken)
    orch.run(cid, reason="test", env=parts.env)
    setattr(parts.docker, where, monkey)
    rec = addons.runs(str(parts.root / cid))[0]
    assert not rec["ok"] and rec["error"] == "RuntimeError: the daemon at (a path) said no" and "(a path)" not in rec["why"]
    assert rec["error"] in capsys.readouterr().err
    row = next(c for c in parts.reg.view()["connectors"] if c["id"] == cid)
    assert row["addon"]["lastRun"]["error"] == rec["error"]


def test_obsidian_never_runs_what_a_note_holds():
    text = "```dataviewjs\nfetch('x')\n```\nuse `$= dv.pages()` or `= this.file`\n<% tp.system %>\n"
    out = addons.defuse(text)
    assert "```dataviewjs" not in out and "`$=" not in out and "`=" not in out and "<%" not in out
    assert addons.defuse("plain ```\ncode\n```\n") == "plain ```\ncode\n```\n"


def test_messages_lose_links_to_other_hosts_and_are_capped(tmp_path):
    d = definition.load(json.dumps(plain(outputs=[{"message": {}}])), custom=True)
    assert addons.link_free("see https://evil.example/x and www.evil.example", []) == \
        "see [link removed] and [link removed]"
    base = str(tmp_path)
    n = sum(addons.queue_messages("my-thing", d, base, ["a", "b", "c", "d"], 1_800_000_000 + i) for i in range(6))
    assert n == addons.MESSAGES_A_DAY
    got = addons.take_messages(str(tmp_path.parent))
    assert got == [] or all(m["title"] == "Thing" for m in got)


def test_queued_messages_are_handed_over_once(parts):
    d = definition.load(json.dumps(dict(plain(outputs=[{"message": {}}]), id="my-thing")), custom=True)
    addons.queue_messages("my-thing", d, str(parts.root / "my-thing"), ["Hello"], 1_800_000_000)
    assert [m["body"] for m in parts.reg.addon_messages()] == ["Hello"]
    assert parts.reg.addon_messages() == []


# ── schedule ─────────────────────────────────────────────────────────────────────────────────────
def test_a_daily_add_on_is_due_once_after_its_time():
    d = plain()
    tz = ZoneInfo("Europe/Berlin")
    at = lambda *a: dt.datetime(*a, tzinfo=tz)  # noqa: E731
    assert addons.due(d, None, at(2026, 12, 7, 1, 0), tz)
    assert not addons.due(d, at(2026, 12, 7, 3, 1), at(2026, 12, 7, 12, 0), tz)
    assert addons.due(d, at(2026, 12, 6, 3, 1), at(2026, 12, 7, 3, 5), tz)
    assert not addons.due(d, at(2026, 12, 6, 3, 1), at(2026, 12, 7, 2, 59), tz)
    assert addons.scheduled_next(d, at(2026, 12, 7, 3, 1), at(2026, 12, 7, 12, 0), tz) == at(2026, 12, 8, 3, 0)


def test_a_weekly_add_on_waits_for_its_day():
    d = plain(schedule={"at": "08:00", "on": ["mon"]})
    tz = ZoneInfo("UTC")
    mon = dt.datetime(2026, 12, 7, 8, 30, tzinfo=tz)               # a Monday
    assert addons.schedule_words(d) == "Mondays at 08:00"
    assert not addons.due(d, mon, mon + dt.timedelta(days=3), tz)
    assert addons.due(d, mon, mon + dt.timedelta(days=7), tz)
    assert addons.scheduled_next(d, mon, mon + dt.timedelta(days=1), tz) == dt.datetime(2026, 12, 14, 8, 0, tzinfo=tz)


def test_every_and_after_in_words():
    assert addons.schedule_words(plain(schedule={"every": "6h"})) == "Every 6 hours"
    r = plain(recipe="backup-copy", schedule={"after": "backup"}, outputs=[{"backupCopy": {}}])
    assert addons.schedule_words(r) == "After the nightly backup" and not addons.due(r, None, dt.datetime.now(dt.timezone.utc))


# ── rollback, pause, remove ──────────────────────────────────────────────────────────────────────
def test_an_update_keeps_the_previous_version_and_rollback_puts_it_back(parts):
    cid = install(parts)
    text, files = example("slack-backup")
    first = parts.reg.digest_of(cid)
    d = json.loads(text)
    d["version"] = 2
    d["addon"]["schedule"] = {"at": "04:30"}
    got, proof = propose_and_prove(parts, text=json.dumps(d), files=files)
    sheet = parts.reg.proposal(got["id"])["addon"]
    assert sheet["changes"] == ["Now runs: Every day at 04:30"] and sheet["previousCode"] == files["addon.py"]
    parts.reg.approve(got["id"], got["digest"])
    row = next(c for c in parts.reg.view()["connectors"] if c["id"] == cid)
    assert row["addon"]["schedule"] == "Every day at 04:30" and row["addon"]["previous"]["digest"] == first
    with pytest.raises(R.Stale):
        parts.reg.rollback(cid, "0" * 64)
    parts.reg.rollback(cid, first)
    assert parts.reg.digest_of(cid) == first
    with pytest.raises(R.Refused) as e:
        parts.reg.rollback(cid, first)
    assert e.value.code == "no_previous"


def test_off_stops_its_runs_and_remove_keeps_its_notes(parts):
    cid = install(parts)
    orch.run(cid, reason="test", env=parts.env)
    parts.reg.set_on(cid, False)
    now = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)
    assert orch.tick(parts.env, now=now) == []
    parts.reg.delete(cid, "keep")
    assert not (parts.root / cid).exists()
    assert (parts.vault / "Add-ons" / "Slack").exists()


def test_a_second_add_on_may_not_take_the_same_folder(parts):
    install(parts)
    text, files = example("slack-backup")
    d = json.loads(text)
    d["id"] = "my-slack-copy"
    d["addon"]["outputs"] = [{"vault": {"folder": "SLACK"}}]
    with pytest.raises(R.Refused) as e:
        parts.reg.propose(json.dumps(d), None, "assistant", files)
    assert "is Slack text backup's" in str(e.value)


# ── recipes ──────────────────────────────────────────────────────────────────────────────────────
def test_a_backup_copy_recipe_is_checked_and_needs_no_proof(parts):
    d = {"id": "my-copy-dropbox", "version": 1, "title": "Backup copy in Dropbox",
         "blurb": "A second copy of your encrypted backup.",
         "addon": {"recipe": "backup-copy", "with": {"kind": "dropbox", "folder": "Suslik backup copy"},
                   "schedule": {"after": "backup"}, "outputs": [{"backupCopy": {}}]}}
    got = parts.reg.propose(json.dumps(d), None, "assistant", {})
    assert "proof" not in got and parts.proved == []
    sheet = parts.reg.proposal(got["id"])["addon"]
    assert sheet["recipe"] == "backup-copy" and sheet["when"] == "After the nightly backup"
    bad = copy.deepcopy(d)
    bad["addon"]["with"]["folder"] = "x\n[other]"
    with pytest.raises(R.Refused):
        parts.reg.propose(json.dumps(bad), None, "assistant", {})
    with pytest.raises(R.Refused):
        parts.reg.propose(json.dumps(d), None, "assistant", {"addon.py": "def run(ctx):\n    pass\n"})


# ── the docker proxy ─────────────────────────────────────────────────────────────────────────────
def test_the_docker_proxy_accepts_an_add_ons_run_and_refuses_a_writable_in(parts):
    import importlib.util
    spec = importlib.util.spec_from_file_location("dockerproxy_addons", os.path.join(ROOT, "stack/dockerproxy/proxy.py"))
    dp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dp)
    policy = dp.Policy("mybot", [str(parts.root), ROOT], realpath=lambda p: p, connectors_root=str(parts.root),
                       engine_paths=[parts.paths.engine, parts.paths.schema])
    d = definition.load(example("slack-backup")[0], custom=True)
    body = orch.spec("my-slack-backup", d, 1, parts.paths)
    assert policy.sandbox_ok(body, body["HostConfig"]) == ""
    proof = orch.spec("proof-p0123456789abcdef", d, 1, parts.paths, proof=True)
    assert policy.sandbox_ok(proof, proof["HostConfig"]) == ""
    d["addon"]["packages"] = ["more-itertools==11.2.1"]
    libs = orch.spec("my-slack-backup", d, 1, parts.paths)
    assert any(b.endswith("/lib:/packages:ro") for b in libs["HostConfig"]["Binds"])
    assert policy.sandbox_ok(libs, libs["HostConfig"]) == ""
    libs["HostConfig"]["Binds"] = [b.replace(":/packages:ro", ":/packages:rw") for b in libs["HostConfig"]["Binds"]]
    assert policy.sandbox_ok(libs, libs["HostConfig"])
    loose = copy.deepcopy(body)
    loose["HostConfig"]["Binds"] = [b.replace(":/in:ro", ":/in:rw") for b in loose["HostConfig"]["Binds"]]
    assert policy.sandbox_ok(loose, loose["HostConfig"])
    other = copy.deepcopy(body)
    other["HostConfig"]["Binds"].append(f"{parts.root}/my-other/in:/in:ro")
    assert policy.sandbox_ok(other, other["HostConfig"])


def test_concurrent_proofs_take_the_run_lock(parts):
    text, files = example("slack-backup")
    a = parts.reg.propose(text, None, "assistant", files)
    d = json.loads(text)
    d["id"], d["addon"]["outputs"] = "my-slack-two", [{"vault": {"folder": "Slack two"}}]
    b = parts.reg.propose(json.dumps(d), None, "assistant", files)
    got = []
    ts = [threading.Thread(target=lambda i=i: got.append(parts.reg.prove(i))) for i in (a["id"], b["id"])]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert [g["state"] for g in got] == ["passed", "passed"]


# ── what the assistant knows, and what it is asked to check ──────────────────────────────────────
@pytest.fixture
def home(parts, tmp_path):
    parts.paths.setting_dirs["OPENCLAW_CONFIG_DIR"] = str(tmp_path / "assistant")
    (tmp_path / "assistant").mkdir()
    return tmp_path / "assistant" / addons.NOTES_FILE


def test_the_assistant_is_told_what_each_add_on_keeps_while_it_is_on(parts, home):
    text, files = example("slack-backup")
    d = json.loads(text)
    d["addon"]["notes"] = "One note per channel per day. Answers: who said what in Slack, and when."
    got = parts.reg.propose(json.dumps(d), None, "assistant", files)
    parts.reg.prove(got["id"])
    sheet = parts.reg.proposal(got["id"])["addon"]
    assert "What it keeps, in the assistant's words (it is told this in every chat): \u201cOne note per channel per day. Answers: who said what in Slack, and when.\u201d" in sheet["writes"]
    assert max(map(len, sheet["writes"])) < 300 and not home.exists()                      # nothing before his approval
    parts.reg.approve(got["id"], got["digest"])
    row = "- Slack text backup (my-slack-backup), folder Add-ons/Slack/ of the vault: One note per channel per day."
    assert row in home.read_text() and home.stat().st_mode & 0o044 == 0o044
    old = install(parts, "bank-mail")                                                      # one without the text: its blurb
    assert f"({old}), folder Add-ons/Bank/ of the vault: {json.loads(example('bank-mail')[0])['blurb']}" in home.read_text()
    parts.reg.set_on(d["id"], False)
    assert "Slack" not in home.read_text()
    parts.reg.delete(old, "keep")
    assert not home.exists()


def test_what_the_assistant_is_told_has_a_limit():
    many = [{"id": f"my-{i}", "title": f"T{i}", "blurb": "b" * 200, "addon": {"outputs": [{"vault": {"folder": f"F{i}"}}]}} for i in range(90)]
    text = addons.what_they_keep(many)
    assert len(text) < addons.NOTES_MAX + 120 and "more: `addons.py list`" in text
    assert addons.what_they_keep([{"id": "my-m", "title": "M", "blurb": "b", "addon": {"outputs": [{"message": {}}]}}]) == ""


def test_the_last_run_is_told_with_the_version_that_ran(parts):
    cid = install(parts)
    assert parts.reg.addon_runs() == []
    orch.run(cid, reason="test", env=parts.env)
    got = parts.reg.addon_runs()[0]
    assert got["run"]["digest"] == got["digest"] == parts.reg.digest_of(cid)
    assert (got["id"], got["on"], got["folder"], got["run"]["ok"]) == (cid, True, "Add-ons/Slack", True)
    (parts.root / cid / "addon.py").write_text("def run(ctx):\n    pass\n")
    got = parts.reg.addon_runs()[0]
    assert got["run"]["digest"] != got["digest"]                                           # another version, not run yet


# ── the health monitor ───────────────────────────────────────────────────────────────────────────
def test_the_health_monitor_names_a_failed_or_late_add_on(monkeypatch):
    import healthcheck
    now = 1_800_000_000.0
    daily, every = {"at": "03:00"}, {"every": "6h"}
    got = healthcheck.addon_problems(now, [
        ("my-a", "Slack text backup", daily, [{"at": now - 3600, "ok": False, "why": "Slack isn't connected."}]),
        ("my-b", "Bank mail", every, [{"at": now - 13 * 3600, "ok": True}]),
        ("my-c", "Fine", daily, [{"at": now - 3600, "ok": True}]),
        ("my-d", "Copy", {"after": "backup"}, []),
        ("my-e", "Weekly", {"at": "08:00", "on": ["mon"]}, [{"at": now - 6 * 86400, "ok": True}]),
    ])
    assert [(p.key, p.msg) for p in got] == [
        ("addon:my-a", "your add-on Slack text backup failed: Slack isn't connected."),
        ("addon:my-b", "your add-on Bank mail has not run for 13 h")]


def test_the_health_monitor_reads_the_add_ons_that_are_on(parts, monkeypatch):
    import healthcheck
    cid = install(parts)
    os.unlink(parts.state / "slack" / "demo.token")
    orch.run(cid, reason="test", env=parts.env)
    monkeypatch.setenv("MYBOT_STATE_DIR", str(parts.state))
    assert [p.key for p in healthcheck.check_addons(dt.datetime.now().timestamp(), {})] == [f"addon:{cid}"]
    parts.reg.set_on(cid, False)
    assert healthcheck.check_addons(dt.datetime.now().timestamp(), {}) == []


# ── the assistant's skill ────────────────────────────────────────────────────────────────────────
def test_the_skill_sends_the_folder_and_says_how_the_tests_went(tmp_path, monkeypatch, capsys):
    import http.server
    import importlib.util
    seen, listed = [], []
    answer = {"id": "p0123456789abcdef", "state": "failed", "why": "test_x failed", "tests": {"passed": 2, "failed": 1}}

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, json.loads(self.rfile.read(int(self.headers["content-length"]))), self.headers["authorization"]))
            self._send({"id": "p0123456789abcdef", "state": "checking"})

        def do_GET(self):
            self._send(listed if self.path == "/internal/connectors" else answer)

        def _send(self, body):
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tok = tmp_path / "token"
    tok.write_text("bearer-x\n")
    monkeypatch.setenv("SUSLIK_CONNECTORS_URL", f"http://127.0.0.1:{srv.server_address[1]}/internal/connectors/proposals")
    monkeypatch.setenv("SUSLIK_NOTIFY_TOKEN_FILE", str(tok))
    spec = importlib.util.spec_from_file_location("addons_skill", os.path.join(ROOT, "openclaw/skills/addons/addons.py"))
    skill = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(skill)
    try:
        assert skill.main(["propose", "--dir", str(EXAMPLES / "slack-backup"), "--chat", "agent:main:x", "--note", "daily Slack backup"]) == 0
        path, body, auth = seen[0]
        assert path == "/internal/connectors/proposals" and auth == "Bearer bearer-x"
        assert sorted(body["files"]) == ["addon.py", "addon_test.py", "samples/slack.json"] and body["note"] == "daily Slack backup"
        assert body["session"] == "agent:main:x"
        with pytest.raises(SystemExit):
            skill.main(["propose", "--dir", str(EXAMPLES / "slack-backup")])           # never without the chat it is checked in
        assert skill.main(["status", "p0123456789abcdef"]) == 0
        capsys.readouterr()
        answer.clear()
        answer.update(id="p0123456789abcdef", state="approved",
                      lastRun={"at": 1796083200, "ok": False, "why": "The run could not be started.", "error": "OSError: no"})
        assert skill.main(["status", "p0123456789abcdef"]) == 0
        assert capsys.readouterr().out == "approved; it failed 2026-12-01 00:00 UTC: The run could not be started. [OSError: no]\n"
        listed.append({"id": "my-photos", "on": True, "title": "Photos", "addon": {
            "folder": "Add-ons/Photos", "lastRun": {"at": 1796083200, "ok": True, "did": "Saved 3 albums."}}})
        listed.append({"id": "oura", "on": False, "title": "Oura"})
        assert skill.main(["list"]) == 0
        assert capsys.readouterr().out == ("my-photos\ton\tPhotos\tAdd-ons/Photos\tran 2026-12-01 00:00 UTC: Saved 3 albums.\n"
                                           "oura\toff\tOura\n")
        assert skill.main(["status", "nope"]) == 2
    finally:
        srv.shutdown()


def test_the_schedule_parts_let_the_apps_say_it_in_their_own_time_format():
    tz = ZoneInfo("Europe/Berlin")
    now = dt.datetime(2026, 12, 7, 10, 0, tzinfo=tz)              # a Monday
    daily = addons.schedule_parts(plain(), now, tz)
    assert daily == {"kind": "daily", "at": int(dt.datetime(2026, 12, 8, 3, 0, tzinfo=tz).timestamp())}
    weekly = addons.schedule_parts(plain(schedule={"at": "08:00", "on": ["fri", "mon"]}), now, tz)
    assert weekly == {"kind": "weekly", "days": ["mon", "fri"], "at": int(dt.datetime(2026, 12, 11, 8, 0, tzinfo=tz).timestamp())}
    assert addons.schedule_parts(plain(schedule={"every": "6h"}), now, tz) == {"kind": "every", "minutes": 360}
    r = plain(recipe="backup-copy", schedule={"after": "backup"}, outputs=[{"backupCopy": {}}])
    assert addons.schedule_parts(r, now, tz) == {"kind": "after"}
