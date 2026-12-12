# SPDX-License-Identifier: AGPL-3.0-only
"""Add-ons that read and forward mail (docs/modules/connectors.md "Add-ons"; scripts/addons.py Gmail and
forward_mail, connectors/engine/addon.py ctx.forward, openclaw/skills/google-actions/addonmail.py): nothing runs or
forwards before the owner approves exactly what was proposed, only emails from the senders it names and only to the
addresses it names, each once, at most perDay a day (then it pauses and tells him), and a pause stops it at once.
Through the orchestrator with the engine played by a fake daemon (test_addons.py), and a fake Gmail service."""
import base64
import datetime as dt
import json
import os
import sys
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "openclaw", "skills", "google-actions"))

import test_addons as T  # noqa: E402
from test_addons import addons, definition, orch  # noqa: E402

import addonmail  # noqa: E402
import gactions  # noqa: E402
import sidecar  # noqa: E402

parts = T.parts
SENDER = "news@airline.example.com"
START = 1_800_000_000


def email(mid, at, sender=SENDER, labels=()):
    return {"id": mid, "threadId": mid, "internalDate": str(at), "labelIds": list(labels),
            "payload": {"mimeType": "text/plain", "headers": [{"name": "From", "value": f"Airline <{sender}>"},
                                                             {"name": "Subject", "value": f"Booking {mid}"}],
                        "body": {"data": base64.urlsafe_b64encode(b"Your booking.").decode()}}}


class FakeMail:
    """The google-actions service's add-on mail operations, over a mailbox the test fills: new mail through the real
    addonmail.new_mail (its sender check and cursor), forwards recorded."""

    def __init__(self):
        self.box = []                   # Gmail messages, newest last
        self.forwarded = []
        self.senders = []               # the senders each forward told the service to check
        self.fail_next = None

    def get(self, url, tok):
        if "?maxResults" in url:
            return {"messages": [{"id": m["id"]} for m in reversed(self.box)]}
        mid = url.rsplit("/", 1)[1].split("?")[0]
        return next(m for m in self.box if m["id"] == mid)

    def __call__(self, path, payload):
        if path == "/addon/mail/new":
            return addonmail.new_mail(payload, get=self.get, token=lambda label: "tok")
        assert path == "/addon/mail/forward"
        if self.fail_next:
            e, self.fail_next = self.fail_next, None
            raise e
        msg = next(m for m in self.box if m["id"] == payload["id"])
        if not addonmail.sender_matches(addonmail.sender_of(msg["payload"]["headers"][0]["value"]), payload["from"]):
            raise addons.MailRefused("refused: the email is not from a sender the add-on may forward", permanent=True)
        self.forwarded.append((payload["id"], tuple(payload["to"])))
        self.senders.append(tuple(payload["from"]))
        return {"forwarded": True}


@pytest.fixture
def mail(parts):
    fake = FakeMail()
    parts.env.gmail = addons.Gmail(call=fake)
    parts.env.clock = lambda: START
    return fake


def install(parts, change=None):
    text, files = T.example("mail-forward")
    d = json.loads(text)
    if change:
        change(d)
    got = parts.reg.propose(json.dumps(d), None, "assistant", files)
    proof = parts.reg.prove(got["id"])
    assert proof["state"] == "passed", proof
    parts.reg.approve(got["id"], got["digest"])
    parts.env.clock = lambda: START
    assert orch.run(d["id"], reason="approve", env=parts.env).state == "ok"     # its first run, at approval: starts now
    return d["id"], got


def run(parts, cid):
    return orch.run(cid, reason="test", env=parts.env)


# ── the description ──────────────────────────────────────────────────────────────────────────────
def test_the_example_is_valid_and_its_sheet_says_whom_from_to_whom_and_how_many():
    d = definition.load(T.example("mail-forward")[0], custom=True)
    c = addons.card(d)
    assert c["when"] == "Every 30 seconds" and addons.schedule_parts(d)["kind"] == "seconds"
    assert c["reads"] == ["Your Gmail account personal: each new email from now on from @airline.example.com, read "
                          "only. The add-on never gets your Google sign-in."]
    assert "only to second@example.net" in c["writes"][0] and "at most 50 a day" in c["writes"][0]
    assert "each one once" in c["writes"][0]


@pytest.mark.parametrize("change, reason", [
    (lambda a: a["inputs"].append({"vault": {"folder": "Gmail"}}), "30s for an add-on that reads only mail"),
    (lambda a: a["schedule"].update(every="29s"), "30s for an add-on that reads only mail"),
    (lambda a: a["outputs"][0]["mailForward"].update(account="work"), "an account its gmail input does not read"),
    (lambda a: a["outputs"][0]["mailForward"].update(to=["a@example.net", "A@example.net"]), "names an address twice"),
    (lambda a: a["outputs"][0]["mailForward"].update(to=["@example.net"]), "must be an email address"),
    (lambda a: a["outputs"][0]["mailForward"].update(perDay=500), "perDay"),
])
def test_what_a_mail_add_on_may_not_say(change, reason):
    d = json.loads(T.example("mail-forward")[0])
    change(d["addon"])
    assert any(reason in r for r in T.reasons(d)), T.reasons(d)


def test_widening_who_gets_it_is_a_new_approval_that_says_so():
    old = definition.load(T.example("mail-forward")[0], custom=True)
    new = json.loads(T.example("mail-forward")[0])
    new["addon"]["outputs"][0]["mailForward"]["to"].append("third@example.net")
    new = definition.load(json.dumps(new), custom=True)
    assert any(x.startswith("Now also writes: ") and "third@example.net" in x for x in addons.changes(old, new))
    assert definition.digest(json.dumps(old), None) != definition.digest(json.dumps(new), None)


# ── no rule without his tap ──────────────────────────────────────────────────────────────────────
def test_nothing_reads_or_forwards_before_he_approves(parts, mail):
    mail.box.append(email("m1", START * 1000 - 1))
    text, files = T.example("mail-forward")
    got = parts.reg.propose(text, None, "assistant", files)
    assert parts.reg.prove(got["id"])["state"] == "passed"
    assert orch.tick(parts.env) == [] and orch.fast(0, env=parts.env, sleep=lambda s: None) == []
    assert mail.forwarded == [] and not (parts.root / "my-mail-forward" / "on").exists()


def _skill():
    import importlib.util
    spec = importlib.util.spec_from_file_location("addons_skill", Path(ROOT, "openclaw", "skills", "addons", "addons.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _gateway_check(body):
    """The gateway's own check of a proposal (suslik/src/connectors.js checkProposal, which the bot's
    /internal/connectors/proposals route runs before passing it on): the files it would send, or its refusal."""
    import subprocess
    js = ("import { checkProposal } from './src/connectors.js';"
          "let s = ''; process.stdin.on('data', (d) => { s += d; }).on('end', () => {"
          " try { process.stdout.write(JSON.stringify({ files: checkProposal(JSON.parse(s)).files })); }"
          " catch (e) { process.stdout.write(JSON.stringify({ refused: e.message })); } });")
    r = subprocess.run(["node", "--input-type=module", "-e", js], cwd=Path(ROOT, "suslik"), input=json.dumps(body),
                       capture_output=True, text=True, timeout=60, check=True)
    return json.loads(r.stdout)


def test_a_mail_add_on_submits_through_the_assistants_own_path(parts, mail, tmp_path):
    """The path the assistant takes, end to end: its skill bundles the folder (openclaw/skills/addons propose --dir),
    the gateway checks the files, the connector service proves it. A mail add-on must come with samples/gmail.json,
    so every one of them must let it through."""
    text, files = T.example("mail-forward")
    assert "samples/gmail.json" in files
    folder = tmp_path / "my-mail-forward"
    for name, body in {"definition.json": text, **files}.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(body)
    body = _skill().bundle(str(folder))
    assert body["files"] == files
    got = _gateway_check(body)
    assert got == {"files": files}
    p = parts.reg.propose(body["definition"], None, "assistant", got["files"])
    assert parts.reg.prove(p["id"])["state"] == "passed"
    parts.reg.approve(p["id"], p["digest"])
    assert addons.read_files(parts.reg.base("my-mail-forward")) == files     # installed with its sample, as approved
    assert parts.reg.digest_of("my-mail-forward") == p["digest"]


def test_every_list_of_an_add_ons_files_is_the_schemas_inputs():
    """The skill, the gateway and the connector service allow exactly addon.py, addon_test.py and a sample per input
    the schema has: one that forgets an input refuses the samples another requires."""
    want = ("addon.py", "addon_test.py", *(f"samples/{k}.json" for k in definition.ADDON_INPUTS))
    assert "gmail" in definition.ADDON_INPUTS
    assert (*addons.FILES, *addons.SAMPLE_FILES) == want
    assert _skill().FILES == want
    for name in want:
        assert _gateway_check({"definition": T.example("mail-forward")[0], "files": {name: "[]"}}) == {"files": {name: "[]"}}
    assert "refused" in _gateway_check({"definition": T.example("mail-forward")[0], "files": {"samples/other.json": "[]"}})


def test_approval_is_for_exactly_what_was_shown(parts, mail):
    text, files = T.example("mail-forward")
    got = parts.reg.propose(text, None, "assistant", files)
    parts.reg.prove(got["id"])
    with pytest.raises(Exception):
        parts.reg.approve(got["id"], "0" * 64)
    assert not (parts.root / "my-mail-forward" / "on").exists()


def test_the_assistant_has_no_way_to_approve():
    js = Path(ROOT, "suslik", "src", "connectors.js").read_text()
    routes = [line for line in js.splitlines() if "app." in line and "/internal/connectors" in line]
    assert routes and not any("approve" in r or "/on'" in r for r in routes)


# ── only what it may, once, capped ───────────────────────────────────────────────────────────────
def test_new_mail_from_its_senders_is_forwarded_once(parts, mail):
    cid, _ = install(parts)
    mail.box += [email("m1", START * 1000 + 10), email("x1", START * 1000 + 20, sender="news@other.example.org"),
                 email("m2", START * 1000 + 30, sender="checkin@mail.airline.example.com"),
                 email("old", START * 1000 - 5000), email("s1", START * 1000 + 40, labels=("SENT",))]
    parts.env.clock = lambda: START + 30
    assert run(parts, cid).state == "ok"
    assert mail.forwarded == [("m1", ("second@example.net",)), ("m2", ("second@example.net",))]
    assert mail.senders == [("@airline.example.com",)] * 2         # the service checks the sender again
    rec = addons.runs(str(parts.root / cid))[0]
    assert rec["ok"] and rec["forwarded"] == 2 and "Forwarded 2 emails." in rec["did"]
    # the next runs: nothing new, nothing again
    parts.env.clock = lambda: START + 60
    run(parts, cid)
    run(parts, cid)
    assert len(mail.forwarded) == 2
    log = (parts.root / cid / "trusted" / "forward-log.jsonl").read_text().splitlines()
    assert [json.loads(x)["id"] for x in log] == ["m1", "m2"] and "example" not in "".join(log)


def test_an_email_read_again_is_not_forwarded_again(parts, mail):
    cid, _ = install(parts)
    mail.box.append(email("m1", START * 1000 + 10))
    parts.env.clock = lambda: START + 30
    run(parts, cid)
    os.unlink(parts.root / cid / "trusted" / "gmail-cursors.json")     # the cursor lost: m1 is handed over again
    parts.env.clock = lambda: START - 10
    run(parts, cid)
    assert [f[0] for f in mail.forwarded] == ["m1"]
    assert addons.runs(str(parts.root / cid))[0]["ok"]


def test_a_forward_interrupted_after_it_was_sent_is_never_sent_again(parts, mail):
    cid, _ = install(parts)
    base = parts.root / cid
    mail.box.append(email("m1", START * 1000 + 10))
    (base / "trusted").mkdir(exist_ok=True)
    (base / "trusted" / "forwarded.json").write_text(json.dumps({"ids": {"m1": {"at": START, "state": "pending"}}, "days": {}}))
    run(parts, cid)
    assert mail.forwarded == []


def test_a_failed_forward_is_tried_again_next_run(parts, mail):
    cid, _ = install(parts)
    mail.box.append(email("m1", START * 1000 + 10))
    mail.fail_next = addons.MailRefused("Gmail could not be reached")
    parts.env.clock = lambda: START + 30
    assert run(parts, cid).state == "failed"
    assert "tried again next run" in addons.runs(str(parts.root / cid))[0]["why"]
    run(parts, cid)
    assert [f[0] for f in mail.forwarded] == ["m1"]


def test_it_may_forward_only_what_it_was_given(parts, mail):
    cid, _ = install(parts)
    base = str(parts.root / cid)
    d = json.loads((parts.root / cid / "definition.json").read_text())
    Path(base, "in").mkdir(exist_ok=True)
    Path(base, "in", "gmail.json").write_text(json.dumps([{"id": "m1", "account": "personal"}]))
    with pytest.raises(addons.Refused, match="did not read for it"):
        addons.forward_mail(cid, d, base, ["m9"], START, gmail=parts.env.gmail)
    assert mail.forwarded == []


def test_the_service_forwards_only_from_its_senders_and_only_with_sending_on(monkeypatch):
    sent = []
    raw = EmailMessage()
    raw["From"], raw["To"], raw["Subject"] = "Other <x@other.example.org>", "alex@example.com", "Hi"
    raw.set_content("Hello")
    msg = {"raw": base64.urlsafe_b64encode(raw.as_bytes()).decode(), "labelIds": ["INBOX"]}
    args = dict(get=lambda url, tok: msg, token=lambda label: "tok", send=lambda data, tok: sent.append(data) or {"id": "f1"})
    payload = {"account": "personal", "id": "m1", "to": ["second@example.net"], "from": ["@airline.example.com"]}
    monkeypatch.setenv("GOOGLE_ACTIONS_SEND", "off")
    with pytest.raises(gactions.ActionError) as e:
        addonmail.forward(payload, **args)
    assert "switched off" in e.value.message
    monkeypatch.setenv("GOOGLE_ACTIONS_SEND", "on")
    with pytest.raises(gactions.ActionError) as e:
        addonmail.forward(payload, **args)
    assert "not from a sender" in e.value.message
    for to in (["@example.net"], [], ["a@example.net"] * 6):
        with pytest.raises(gactions.ActionError):
            addonmail.forward(dict(payload, to=to), **args)
    assert sent == []
    assert addonmail.forward(dict(payload, **{"from": ["x@other.example.org"]}), **args)["forwarded"]
    assert len(sent) == 1


def test_a_forward_keeps_the_text_the_html_and_every_attachment():
    raw = EmailMessage()
    raw["From"], raw["To"], raw["Subject"], raw["Date"] = SENDER, "alex@example.com", "Your trip", "Mon, 7 Dec 2026 09:00 +0000"
    raw.set_content("Plain words")
    raw.add_alternative("<p>Rich words</p>", subtype="html")
    raw.add_attachment(b"%PDF-1.4 itinerary", maintype="application", subtype="pdf", filename="itinerary.pdf")
    raw.add_attachment(b"BEGIN:VCALENDAR", maintype="text", subtype="calendar", filename="flight.ics")
    fwd = BytesParser(policy=policy.default).parsebytes(addonmail.forward_message(raw.as_bytes(), ["second@example.net"]).as_bytes())
    assert fwd["To"] == "second@example.net" and fwd["Subject"] == "Fwd: Your trip"
    assert "Forwarded message" in fwd.get_body(("plain",)).get_content() and "Plain words" in fwd.get_body(("plain",)).get_content()
    assert "Rich words" in fwd.get_body(("html",)).get_content()
    got = {p.get_filename(): p.get_payload(decode=True) for p in fwd.iter_attachments()}
    assert got == {"itinerary.pdf": b"%PDF-1.4 itinerary", "flight.ics": b"BEGIN:VCALENDAR"}


def test_the_reader_checks_the_sender_itself_and_moves_its_cursor():
    box = [email("a", 1000, sender="x@airline.example.com"), email("b", 2000, sender="x@notairline.example.com"),
           email("c", 2000, sender="y@AIRLINE.example.com")]
    get = FakeMail.get.__get__(type("B", (), {"box": box})())
    got = addonmail.new_mail({"account": "personal", "from": ["@airline.example.com"], "after": 500, "seen": []},
                             get=get, token=lambda label: "tok")
    assert [m["id"] for m in got["messages"]] == ["a", "c"] and got["after"] == 2000 and got["seen"] == ["c"]
    again = addonmail.new_mail({"account": "personal", "from": ["@airline.example.com"], "after": 2000, "seen": ["c"]},
                               get=get, token=lambda label: "tok")
    assert again["messages"] == []


def test_the_day_cap_pauses_it_and_tells_him(parts, mail):
    cid, _ = install(parts, lambda d: d["addon"]["outputs"][0]["mailForward"].update(perDay=2))
    mail.box += [email(f"m{i}", START * 1000 + 10 + i) for i in range(3)]
    parts.env.clock = lambda: START + 30
    assert run(parts, cid).state == "failed"
    assert [f[0] for f in mail.forwarded] == ["m0", "m1"]
    assert not (parts.root / cid / "on").exists()
    assert "limit for the day" in addons.runs(str(parts.root / cid))[0]["why"]
    notes = parts.reg.addon_messages()
    assert len(notes) == 1 and notes[0]["notice"] is True and "forwarded 2 emails today" in notes[0]["body"]
    # paused: no run, no forward, until he turns it on
    later = dt.datetime.fromtimestamp(START + 3600, dt.timezone.utc)
    assert orch.tick(parts.env, now=later) == [] and len(mail.forwarded) == 2


def due_now(parts, cid):
    """Its last run long ago by the wall clock `fast` reads, so it is due now."""
    rec = addons.runs(str(parts.root / cid))
    Path(parts.root / cid / addons.RUN_FILE).write_text(json.dumps({"runs": [dict(rec[0], at=0)]}))


def test_the_code_may_forward_only_an_email_it_was_given():
    d = definition.load(T.example("mail-forward")[0], custom=True)
    ctx = T.engine_addon.Context(d, {"gmail": [{"id": "m1"}]}, Path("/nonexistent"))
    ctx.forward({"id": "m1"})
    ctx.forward("m1")
    assert ctx.forwards == ["m1"]
    with pytest.raises(T.engine_addon.Failed, match="did not read for it"):
        ctx.forward("m2")
    bare = definition.load(json.dumps(T.plain()), custom=True)
    with pytest.raises(T.engine_addon.Failed, match="does not say it forwards"):
        T.engine_addon.Context(bare, {}, Path("/nonexistent")).forward("m1")


# ── stop ─────────────────────────────────────────────────────────────────────────────────────────
def test_a_pause_stops_it_at_once(parts, mail):
    cid, _ = install(parts)
    other, _ = install(parts, lambda d: d.update(id="my-mail-other"))      # another fast add-on keeps `fast` going
    due_now(parts, cid)
    parts.reg.set_on(cid, False)
    mail.box.append(email("m1", START * 1000 + 10))
    assert cid not in [c for c, _ in orch.fast(0.5, env=parts.env, sleep=lambda s: None)]
    parts.reg.set_on(other, False)
    later = dt.datetime.fromtimestamp(START + 3600, dt.timezone.utc)
    assert orch.tick(parts.env, now=later) == [] and mail.forwarded == []


def test_a_pause_during_its_run_forwards_nothing(parts, mail):
    cid, _ = install(parts)
    mail.box.append(email("m1", START * 1000 + 10))
    parts.env.clock = lambda: START + 30
    parts.docker.hook = lambda body: os.unlink(parts.root / cid / "on")
    assert run(parts, cid).state == "failed" and mail.forwarded == []


def test_the_fast_job_runs_a_due_mail_add_on(parts, mail):
    cid, _ = install(parts)
    mail.box.append(email("m1", START * 1000 + 10))
    parts.env.clock = lambda: START + 30
    due_now(parts, cid)
    assert [c for c, _ in orch.fast(0.5, env=parts.env, sleep=lambda s: None)] == [cid]
    assert [f[0] for f in mail.forwarded] == ["m1"]


# ── the service answers the add-ons' side only ───────────────────────────────────────────────────
def test_the_mail_operations_answer_only_the_add_ons_network(monkeypatch):
    body = json.dumps({"account": "personal", "id": "m1", "to": ["second@example.net"]}).encode()
    for path in addonmail.OPERATIONS:
        assert sidecar.handle("POST", path, body)[0] == 404                       # the assistant, on mcp
        assert sidecar.handle("POST", path, body, from_contacts=True)[0] == 404
    assert sidecar.handle("POST", "/draft", b"{}", from_addons=True)[0] == 404    # nothing else for the add-ons' side
    assert sidecar.handle("GET", "/accounts", b"", from_addons=True)[0] == 404
    monkeypatch.setenv("GOOGLE_ACTIONS_ADDON_NET", "10.213.7.104/29")
    assert sidecar.addon_caller("10.213.7.106") and not sidecar.addon_caller("10.213.7.10")
