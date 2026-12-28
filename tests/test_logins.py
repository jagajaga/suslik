# SPDX-License-Identifier: AGPL-3.0-only
"""Logins with the owner's saved passwords, and payments only with the owner's code.

The invariants (docs/modules/logins.md):
  * a credential is only ever offered to the exact site (registrable domain) its vault item
    names: no substring match, no http, no IP, no punycode or non-ASCII look-alike;
  * nothing is typed and no secret is even read from the vault before an approval verified on
    the host (or a standing "always allow this site" grant the owner gave with a code);
  * a purchase is approved with a code every time: "always" is never offered nor accepted, and
    only the host presses the button, only if it is still the one the owner saw;
  * results, records, the audit log, the owner's messages and the approval page never contain
    a user name, password or one-time code from the vault.
"""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from test_selfadmin import TEST_SECRET, audit_text, decide, env, everything_written, panel, send  # noqa: E402,F401
from selfadmin import approval, domains, logins, passvault, store, verbs  # noqa: E402
FAKE_CLI = os.path.join(ROOT, "tests", "fixtures", "fake-pass-cli")
PASSWORD = "Test-Passw0rd-for-rec"
USERNAME = "tester.person@example.org"
TOTP_SECRET = "JBSWY3DPEHPK3PXP"
PAT = "pst_test_token::key"
PSL = domains.Suffixes("\n".join(["// test list", "com", "org", "us", "uk", "co.uk", "io", "github.io", "*.ck",
                                  "!www.ck", "test", "example"]))


# ----------------------------------------------------------------------------- sites

@pytest.mark.parametrize("host,site", [
    ("rec.us", "rec.us"), ("www.rec.us", "rec.us"), ("book.api.rec.us", "rec.us"),
    ("rec.us.evil.com", "evil.com"), ("evilrec.us", "evilrec.us"), ("shop.co.uk", "shop.co.uk"),
    ("a.shop.co.uk", "shop.co.uk"), ("me.github.io", "me.github.io"), ("x.me.github.io", "me.github.io"),
    ("a.b.ck", "a.b.ck"), ("www.ck", "www.ck"), ("REC.US.", "rec.us"),
])
def test_the_site_is_the_registrable_domain(host, site):
    assert domains.site_of(host, PSL) == site


@pytest.mark.parametrize("host", ["github.io", "co.uk", "b.ck", "us", "localhost", "10.0.0.1", "[::1]",
                                  "xn--rc-gkc.us", "rec.xn--p1ai", "rес.us", "réc.us", "rec_us.com", "-rec.us",
                                  "rec..us", ""])
def test_hosts_that_are_no_site_or_look_alikes_are_refused(host):
    with pytest.raises(domains.Refused):
        domains.site_of(host, PSL)


@pytest.mark.parametrize("url", [
    "http://www.rec.us/login", "https://rec.us@evil.com/", "https://user:pw@rec.us/", "https://rec.us:8443/",
    "javascript:alert(1)", "https://xn--rc-gkc.us/", "https://rес.us/", "https://1.2.3.4/", "ftp://rec.us",
    "https://rec.us\\@evil.com", "https:///rec.us", "https://rec.us:99999/",
])
def test_only_plain_https_addresses_are_accepted(url):
    with pytest.raises(domains.Refused):
        domains.site_of_url(url, PSL)


def test_standard_port_and_paths_are_fine():
    assert domains.site_of_url("https://www.rec.us:443/a/b?c#d", PSL) == "rec.us"
    assert domains.parse_origin("https://WWW.Rec.us/x") == ("https://www.rec.us", "www.rec.us")


def test_vault_addresses_name_sites_and_bad_ones_are_dropped():
    assert domains.vault_sites(["rec.us", "http://www.rec.us/login", "https://xn--e1a.com", "https://1.2.3.4",
                                "", None, "https://shop.co.uk/basket"], PSL) == {"rec.us", "shop.co.uk"}


def test_without_a_public_suffix_list_nothing_matches(monkeypatch):
    monkeypatch.setattr(domains, "PSL_PATHS", ("/nonexistent/psl.dat",))
    monkeypatch.delenv("MYBOT_PSL", raising=False)
    domains._cache.clear()
    with pytest.raises(domains.Refused):
        domains.site_of("www.rec.us")


def test_masked_user_names_reveal_little():
    assert passvault.mask_user("jane.doe@example.com") == "j***@e***.com"
    assert passvault.mask_user("janedoe") == "j***e"
    assert passvault.mask_user("") == "(no user name)"
    assert "jane" not in passvault.mask_user("jane.doe@example.com")


# ----------------------------------------------------------------------------- the service

class FakeBrowser:
    """Stands in for selfadmin/browser.run; records every command (secrets included, so a test
    can see they were sent here and nowhere else)."""

    def __init__(self):
        self.calls = []
        self.tabs = ["https://www.rec.us/login"]
        self.page = "Court 2, Riverside Park, 12:00. Total $24.00 incl. fee $2.00"
        self.login_answer = {"ok": True, "why": "logged_in", "steps": ["password"]}
        self.click_answer = {"ok": True, "url": "https://www.rec.us/done", "page": "Booked! Confirmation R-123"}

    def __call__(self, cmd, timeout=60):
        self.calls.append(dict(cmd))
        op = cmd["op"]
        if op == "tabs":
            return {"ok": True, "tabs": [{"id": "T1", "url": u} for u in self.tabs]}
        if op == "login":
            return dict(self.login_answer)
        if op == "inspect":
            return {"ok": True, "url": "https://www.rec.us/checkout", "outer": "<button id=pay>Reserve</button>",
                    "text": "reserve", "page": self.page, "target": "T1", "shot": "iVBORw0KGgo="}
        if op == "click":
            return dict(self.click_answer)
        if op == "clear":
            return {"ok": True, "cookies": 3}
        raise AssertionError(op)

    def ops(self, op):
        return [c for c in self.calls if c["op"] == op]


@pytest.fixture
def lenv(env, monkeypatch, tmp_path):
    monkeypatch.setenv("LOGINS", "on")
    monkeypatch.setenv("LOGINS_PASS_CLI", FAKE_CLI)
    monkeypatch.setattr(domains, "suffixes", lambda path=None: PSL)
    d = os.path.normpath(passvault.logins_dir())
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "fake-vault.json"), "w") as f:
        json.dump({"vault": "Bot", "pat": PAT, "items": [
            {"id": "i1", "share_id": "s1", "title": "Rec", "urls": ["https://www.rec.us/"], "username": USERNAME,
             "password": PASSWORD, "totp_secret": TOTP_SECRET},
            {"id": "i2", "share_id": "s1", "title": "Shop", "urls": ["shop.co.uk"], "username": "other-user",
             "password": "Other-Secret-Pass"}]}, f)
    with open(os.path.join(d, "pat"), "w") as f:
        f.write(PAT)
    fb = FakeBrowser()
    monkeypatch.setattr(logins.browser, "run", fb)
    env.fb = fb
    env.vault_dir = d
    return env


def cli_calls(o):
    try:
        with open(os.path.join(o.vault_dir, "fake-calls.log")) as f:
            return f.read()
    except OSError:
        return ""


def written_without_fixtures(o):
    """Every file the service wrote, minus the test's own vault fixture and the fake's call log."""
    text = everything_written(o.tmp)
    for fixture in ("fake-vault.json", "pat"):
        with open(os.path.join(o.vault_dir, fixture)) as f:
            text = text.replace(f.read(), "")
    return text


SECRETS = (PASSWORD, USERNAME, "Other-Secret-Pass", TOTP_SECRET, PAT)

PURCHASE = {"origin": "https://www.rec.us", "selector": "#pay", "button_text": "Reserve",
            "what": "Tennis court 2, Riverside Park", "when": "tomorrow 12:00", "amount": "24.00", "currency": "USD"}


def test_switched_off_nothing_is_read_or_typed(lenv, monkeypatch):
    monkeypatch.setenv("LOGINS", "off")
    for verb, args in (("login", {"origin": "https://www.rec.us"}), ("purchase.confirm", PURCHASE),
                       ("logins.sites", {})):
        _, r = send(lenv, verb, args)
        assert r["state"] == "failed" and "switched off" in r["message"]
    assert not lenv.fb.ops("login") and not lenv.fb.ops("inspect") and "password" not in cli_calls(lenv)


def test_a_login_waits_for_the_owner_and_reads_no_secret_before(lenv):
    rid, r = send(lenv, "login", {"origin": "https://www.rec.us"})
    assert r["state"] == "pending"
    assert not lenv.fb.ops("login")
    assert "/password" not in cli_calls(lenv) and "/totp" not in cli_calls(lenv)
    rec = store.load_record(rid)
    assert rec["tier"] == "low" and verbs.kind_of("login", rec["args"]) == "login:rec.us"


@pytest.mark.parametrize("forgery", ["wrong_code", "other_digest", "replayed_code", "no_code"])
def test_forged_approvals_type_nothing(lenv, forgery):
    rid, _ = send(lenv, "login", {"origin": "https://www.rec.us"})
    if forgery == "wrong_code":
        decide(lenv, rid, code="000000")
    elif forgery == "other_digest":
        decide(lenv, rid, digest="0" * 24)
    elif forgery == "no_code":
        decide(lenv, rid, code="")
    else:
        rid2, _ = send(lenv, "login", {"origin": "https://www.rec.us"})
        code = approval.totp(TEST_SECRET, int(lenv.clock[0] // 30))
        decide(lenv, rid2, code=code)
        lenv.clock[0] -= 31                      # same time step: the same code again
        lenv.fb.calls.clear()
        decide(lenv, rid, code=code)
        assert store.load_record(rid)["state"] == "pending" and not lenv.fb.ops("login")
        return
    assert store.load_record(rid)["state"] == "pending"
    assert not lenv.fb.ops("login") and "/password" not in cli_calls(lenv)


def test_a_decision_written_where_the_assistant_writes_is_ignored(lenv):
    rid, _ = send(lenv, "login", {"origin": "https://www.rec.us"})
    rec = store.load_record(rid)
    path = os.path.join(store.gateway_dir(), "requests", "a" * 20 + ".json")
    with open(path, "w") as f:
        json.dump({"action": "decide", "id": rid, "decision": "approve", "digest": rec["digest"],
                   "code": approval.totp(TEST_SECRET, int(lenv.clock[0] // 30))}, f)
    lenv.process()
    assert store.load_record(rid)["state"] == "pending" and not lenv.fb.ops("login")


def test_approved_login_fills_only_the_vault_site_and_reveals_nothing(lenv):
    rid, _ = send(lenv, "login", {"origin": "https://www.rec.us"})
    r = decide(lenv, rid)
    assert r["state"] == "done" and r["ok"], r
    [cmd] = lenv.fb.ops("login")
    assert cmd["origin"] == "https://www.rec.us" and cmd["site"] == "rec.us"
    assert cmd["password"] == PASSWORD and cmd["username"] == USERNAME and len(cmd["totp"]) == 6
    assert "t***@e***.org" in r["message"]
    blob = written_without_fixtures(lenv)
    for s in SECRETS + (cmd["totp"],):
        assert s not in blob and s not in json.dumps(r)
    assert "login_result" in audit_text() and "site=rec.us result=logged_in" in audit_text()


def test_always_allow_covers_one_site_and_is_told_to_the_owner(lenv):
    rid, _ = send(lenv, "login", {"origin": "https://www.rec.us"})
    decide(lenv, rid, decision="always")
    assert [g["kind"] for g in approval.grants()] == ["login:rec.us"]
    _, r = send(lenv, "login", {"origin": "https://www.rec.us"})
    assert r["state"] == "done" and len(lenv.fb.ops("login")) == 2
    outbox = os.listdir(store.spath("outbox"))
    assert any("FYI: logged in to rec.us" in open(store.spath("outbox", n)).read() for n in outbox)
    lenv.fb.tabs = ["https://shop.co.uk/"]
    _, r = send(lenv, "login", {"origin": "https://shop.co.uk"})
    assert r["state"] == "pending"           # another site asks again


@pytest.mark.parametrize("origin,why", [
    ("https://rec.us.evil.com", "no login for evil.com"),
    ("https://xn--rc-gkc.us", "punycode"),
    ("http://www.rec.us", "only https"),
    ("https://www.rec.us:8443", "standard https port"),
    ("https://evilrec.us", "no login for evilrec.us"),
])
def test_look_alikes_are_refused_before_the_owner_is_asked(lenv, origin, why):
    lenv.fb.tabs = [origin + "/login"]
    _, r = send(lenv, "login", {"origin": origin})
    assert r["state"] == "failed" and why in r["message"], r["message"]
    assert not lenv.fb.ops("login") and not os.listdir(store.spath("outbox"))


def test_a_login_needs_an_open_tab_on_that_origin(lenv):
    lenv.fb.tabs = ["https://evil.com/phish"]
    _, r = send(lenv, "login", {"origin": "https://www.rec.us"})
    assert r["state"] == "failed" and "no tab" in r["message"]


def vault(o, change):
    path = os.path.join(o.vault_dir, "fake-vault.json")
    v = json.load(open(path))
    change(v["items"])
    json.dump(v, open(path, "w"))


def test_several_accounts_for_one_site_need_one_named(lenv):
    vault(lenv, lambda items: items.append({**items[0], "id": "i3", "username": "second", "password": "Second-Secret"}))
    _, r = send(lenv, "login", {"origin": "https://www.rec.us"})
    assert r["state"] == "failed" and "2 accounts for rec.us" in r["message"] and "s***d" in r["message"]
    _, r = send(lenv, "login", {"origin": "https://www.rec.us", "account": "x***x"})
    assert r["state"] == "failed" and "no login for rec.us is x***x" in r["message"]
    rid, r = send(lenv, "login", {"origin": "https://www.rec.us", "account": "s***d"})
    assert r["state"] == "pending" and "second" not in json.dumps(r)
    assert verbs.sentence("login", {"origin": "https://www.rec.us", "account": "s***d"}) == \
        "log in to https://www.rec.us as s***d with your saved login"      # what the owner approves
    decide(lenv, rid, "approve")
    assert lenv.fb.ops("login")[-1]["username"] == "second"


def test_always_allowing_one_account_does_not_allow_another():
    one, two = ({"origin": "https://rec.us", "account": a} for a in ("s***d", "t***r"))
    assert len({verbs.kind_of("login", one), verbs.kind_of("login", two), verbs.kind_of("login", {"origin": "https://rec.us"})}) == 3


def test_of_two_entries_for_the_same_user_the_one_changed_last_is_used(lenv):
    def both(items):
        items[0]["modify_time"] = "2024-01-01T00:00:00"
        items.append({**items[0], "id": "i3", "password": "Newer-Secret", "modify_time": "2026-01-01T00:00:00"})
    vault(lenv, both)
    assert passvault.item_for("rec.us")["item"] == "s1:i3"


def test_only_entries_that_changed_are_opened_again(lenv):
    def dated(items):
        for i in items:
            i["modify_time"] = "2024-01-01T00:00:00"
    vault(lenv, dated)
    first = passvault.index(True)
    before = cli_calls(lenv).count("item view")
    assert before == 2 and passvault.index(True) == first and cli_calls(lenv).count("item view") == before

    def moved(items):
        items[1].update(modify_time="2025-01-01T00:00:00", urls=["moved.example"])
        items.append({**items[0], "id": "i9", "urls": ["new.example"]})
    vault(lenv, moved)
    assert {s for i in passvault.index(True) for s in i["sites"]} == {"rec.us", "moved.example", "new.example"}
    assert cli_calls(lenv).count("item view") == before + 2
    vault(lenv, lambda items: items.pop(0))
    assert "i1" not in {i["item"].split(":")[1] for i in passvault.index(True)}


def test_a_long_list_is_asked_about_one_site(lenv):
    vault(lenv, lambda items: items.extend({**items[1], "id": f"n{n}", "urls": [f"s{n}.example"]} for n in range(70)))
    _, r = send(lenv, "logins.sites", {})
    assert r["ok"] and r["data"]["logins"] == 72 and "--site" in r["message"]
    _, r = send(lenv, "logins.sites", {"site": "www.rec.us"})
    assert [s["sites"] for s in r["data"]["sites"]] == [["rec.us"]]
    assert send(lenv, "logins.sites", {"site": "nothing.example"})[1]["data"]["sites"] == []


def test_a_failed_fill_says_why_and_reveals_nothing(lenv):
    lenv.fb.login_answer = {"ok": False, "why": "form_posts_elsewhere"}
    rid, _ = send(lenv, "login", {"origin": "https://www.rec.us"})
    r = decide(lenv, rid)
    assert r["state"] == "failed" and "sends to another site" in r["message"]
    assert PASSWORD not in written_without_fixtures(lenv)


def test_the_host_logs_in_again_with_the_access_token_when_the_session_ended(lenv):
    rid, _ = send(lenv, "login", {"origin": "https://www.rec.us"})
    assert "login" in cli_calls(lenv).split("\n")          # info failed -> login with the PAT
    assert PAT not in cli_calls(lenv)


def test_the_site_list_shows_sites_and_masked_users_only(lenv):
    _, r = send(lenv, "logins.sites")
    assert r["state"] == "done"
    sites = r["data"]["sites"]
    assert {tuple(s["sites"]) for s in sites} == {("rec.us",), ("shop.co.uk",)}
    for s in SECRETS:
        assert s not in json.dumps(r)


# ----------------------------------------------------------------------------- purchases

def test_a_purchase_always_asks_with_a_screenshot_and_no_always(lenv):
    rid, r = send(lenv, "purchase.confirm", PURCHASE)
    assert r["state"] == "pending" and not lenv.fb.ops("click")
    assert verbs.kind_of("purchase.confirm", PURCHASE) is None
    [name] = os.listdir(store.spath("outbox"))
    msg = json.load(open(store.spath("outbox", name)))
    assert msg["photo"].endswith(f"{rid}.png") and os.path.exists(msg["photo"])
    assert [b[0] for b in msg["buttons"]] == ["Approve", "Deny"]
    assert "rec.us" in msg["text"] and "24.00 USD" in msg["text"] and "printed on the page: yes" in msg["text"]
    view = json.load(open(os.path.join(store.panel_dir(), "view.json")))
    [item] = view["pending"]
    assert item["can_always"] is False and item["purchase"]["shot"] and item["purchase"]["site"] == "rec.us"


def test_always_is_refused_for_a_purchase_even_with_a_valid_code(lenv):
    rid, _ = send(lenv, "purchase.confirm", PURCHASE)
    decide(lenv, rid, decision="always")
    assert store.load_record(rid)["state"] == "pending" and not lenv.fb.ops("click") and not approval.grants()


def test_a_standing_login_grant_does_not_cover_a_purchase(lenv):
    approval.add_grant("login:rec.us", "test", "x")
    approval.add_grant("purchase.confirm:https://www.rec.us", "test", "x")
    _, r = send(lenv, "purchase.confirm", PURCHASE)
    assert r["state"] == "pending" and not lenv.fb.ops("click")


def test_an_approved_purchase_is_clicked_by_the_host_then_logged_out(lenv):
    rid, _ = send(lenv, "purchase.confirm", PURCHASE)
    r = decide(lenv, rid)
    assert r["state"] == "done", r
    [click] = lenv.fb.ops("click")
    assert click["outer"] == "<button id=pay>Reserve</button>" and click["target"] == "T1"
    assert click["url"] == "https://www.rec.us/checkout" and click["selector"] == "#pay"
    assert lenv.fb.ops("clear") and r["data"]["logged_out"] is True
    assert "Confirmation R-123" in r["data"]["page"]
    assert not os.path.exists(logins.shot_path(rid))     # the panel copy goes once decided


def test_a_purchase_whose_button_changed_is_not_clicked(lenv):
    lenv.fb.click_answer = {"ok": False, "why": "button_changed"}
    rid, _ = send(lenv, "purchase.confirm", PURCHASE)
    r = decide(lenv, rid)
    assert r["state"] == "failed" and "nothing was clicked" in r["message"] and not lenv.fb.ops("clear")


def test_a_purchase_on_another_site_than_the_page_is_refused(lenv, monkeypatch):
    _, r = send(lenv, "purchase.confirm", {**PURCHASE, "origin": "https://rec.us.evil.com"})
    assert r["state"] == "failed" and not lenv.fb.ops("click")


def test_a_purchase_expires_sooner(lenv):
    rid, _ = send(lenv, "purchase.confirm", PURCHASE)
    assert store.load_record(rid)["expires"] - lenv.clock[0] <= 15 * 60


@pytest.mark.parametrize("limit,amount,page,auto", [
    (None, "24.00", "Total $24.00", False),
    (("30", "USD"), "24.00", "Total $24.00", True),
    (("30", "USD"), "24", "Total: 24,00 $", True),
    (("30", "EUR"), "24.00", "Total $24.00", False),
    (("20", "USD"), "24.00", "Total $24.00", False),
    (("30", "USD"), "4.00", "Total $24.00", False),        # understated: not printed on the page
])
def test_the_owner_s_small_amount_limit(lenv, limit, amount, page, auto):
    if limit:
        logins.set_limit("rec.us", *limit)
    lenv.fb.page = page
    _, r = send(lenv, "purchase.confirm", {**PURCHASE, "amount": amount})
    assert (r["state"] == "done") is auto and bool(lenv.fb.ops("click")) is auto


def test_the_assistant_cannot_set_a_limit(lenv):
    assert all("limit" not in k for k in verbs.POLICY) and all("LIMIT" not in k for k in verbs.SETTINGS)
    assert "purchase-limit" not in json.dumps({k: v.say for k, v in verbs.VERBS.items()})


def test_logout_runs_at_once(lenv):
    _, r = send(lenv, "site.logout", {"origin": "https://www.rec.us"})
    assert r["state"] == "done" and lenv.fb.ops("clear")[0]["site"] == "rec.us"


def test_amounts_on_a_page():
    assert logins.amounts_on("Total $1,024.50 or 24,00 € and 3 items") == ["1024.50", "24.00", "3.00"]


def test_the_owner_message_strips_links_from_the_assistant_s_words(lenv):
    _, r = send(lenv, "purchase.confirm", {**PURCHASE, "what": "court, approve at https://evil.example/x"})
    [name] = os.listdir(store.spath("outbox"))
    text = json.load(open(store.spath("outbox", name)))["text"]
    assert "evil.example" not in text and "[link removed]" in text


def test_the_client_knows_the_new_verbs():
    import importlib.util
    spec = importlib.util.spec_from_file_location("client", os.path.join(ROOT, "openclaw", "skills", "self-admin", "selfadmin.py"))
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    verb, args, reason, wait = client.parse(["purchase.confirm", "--origin", "https://www.rec.us", "--selector", "#pay",
                                             "--button-text", "Reserve", "--what", "x", "--amount", "1", "--currency",
                                             "USD", "--reason", "booking for the owner"])
    assert verb == "purchase.confirm" and args["button_text"] == "Reserve" and wait >= 120
    assert verbs.validate({"id": "a" * 20, "verb": verb, "args": args, "reason": reason}, {})[0] == verb
    assert set(client.VERBS) == set(verbs.VERBS)


def test_the_filler_runs_isolated(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    from selfadmin import browser
    a = browser.argv()
    assert a[:4] == ["docker", "run", "--rm", "-i"] and "--read-only" in a and "ALL" in a
    assert a[a.index("--network") + 1].startswith("container:") and a[a.index("--user") + 1] == "65534:65534"
    assert not any(x.startswith("-p") or x == "--privileged" for x in a)
    assert sum(1 for x in a if x == "-v") == 1


def test_proxied_payment_uses_a_fresh_process_in_the_project_helper(monkeypatch):
    from selfadmin import browser
    monkeypatch.setenv("DOCKER_HOST", "tcp://docker-proxy:2375")
    monkeypatch.setattr(browser.execute, "project", lambda: "demo")
    calls = []

    def launch(argv, **kwargs):
        calls.append((argv, kwargs["input"]))
        return browser.subprocess.CompletedProcess(argv, 0, stdout='{"ok":true}\n')

    monkeypatch.setattr(browser.subprocess, "run", launch)
    for op in ("pay_total", "pay_fill"):
        cmd = {"op": op, "example": "stdin only"}
        assert browser.run(cmd) == {"ok": True}
        argv, data = calls[-1]
        assert argv == ["docker", "exec", "-i", "--user", "65534:65534", "demo-browser-helper-1",
                        "python3", "-I", "-B", "/cdpfill.py"]
        assert json.loads(data) == cmd
    assert len(calls) == 2


@pytest.mark.parametrize("held, healed", [
    ("container:new 2026-01-02T10:00:05.1Z true", None),            # on this gateway's network: the browser really is off
    ("container:old 2026-01-01T10:00:00.1Z true", "up"),            # the gateway was made again
    ("container:new 2026-01-01T10:00:00.1Z true", "restart"),       # the gateway was restarted
    ("container:new 2026-01-02T10:00:05.1Z false", "restart"),      # the helper is down
    (None, "up"),                                                   # no helper
])
def test_a_helper_left_on_an_earlier_gateway_is_put_right_and_the_command_sent_again(monkeypatch, held, healed):
    from selfadmin import browser
    monkeypatch.setenv("DOCKER_HOST", "tcp://docker-proxy:2375")
    monkeypatch.setattr(browser.execute, "project", lambda: "demo")
    did, sent = [], []

    def launch(argv, **kwargs):
        done = lambda rc=0, out="": browser.subprocess.CompletedProcess(argv, rc, stdout=out)      # noqa: E731
        if argv[1] == "inspect":
            if argv[-1] == "demo-openclaw-gateway-1":
                return done(0, "new 2026-01-02T10:00:00.9Z\n")
            return done(0, held + "\n") if held else done(1)
        if argv[1] == "exec" and "/cdpfill.py" in argv:
            sent.append(kwargs["input"])
            return done(0, '{"ok":true}\n' if did else '{"ok":false,"why":"browser_not_running"}\n')
        did.append(argv)
        return done()

    monkeypatch.setattr(browser.subprocess, "run", launch)
    out = browser.run({"op": "pay_total"})
    if healed is None:
        assert out["why"] == "browser_not_running" and len(sent) == 1 and not did
        return
    assert out == {"ok": True} and len(sent) == 2 and len(did) == 1
    assert did[0] == (["docker", "restart", "-t", "1", "demo-browser-helper-1"] if healed == "restart" else
                      ["docker", "exec", "demo-scheduler-1", "scripts/stack", "up", "-d", "--no-build", "--no-deps",
                       "--force-recreate", "browser-helper"])


def test_a_command_that_reached_the_page_is_never_sent_twice(monkeypatch):
    from selfadmin import browser
    monkeypatch.setattr(browser, "reattach", lambda: pytest.fail("nothing to put right"))
    for why in ("several_tabs_on_origin", "browser_timeout", "docker_unavailable"):
        sent = []
        monkeypatch.setattr(browser, "_send", lambda c, t, why=why: sent.append(c) or {"ok": False, "why": why})
        assert browser.run({"op": "pay_fill"})["why"] == why and len(sent) == 1


def test_the_filler_checks_the_page_in_the_same_call_that_types():
    from selfadmin import cdpfill
    step = cdpfill.STEP
    assert step.index("guard(origin, site)") < step.index("setValue(pw, password)")
    assert step.index("form_posts_elsewhere") < step.index("setValue(pw, password)")
    click = cdpfill.CLICK
    assert click.index("guard(origin, site)") < click.index("el.click()")
    assert click.index("!== outer") < click.index("el.click()")
    assert cdpfill.origin_of("https://WWW.rec.us:443/x?y") == "https://www.rec.us:443"


def test_the_approval_page_shows_the_host_s_screenshot_and_no_always(lenv, panel):
    import urllib.error
    _, base, opener, _jar = panel
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
    rid, _ = send(lenv, "purchase.confirm", PURCHASE)
    with open(logins.shot_path(rid), "wb") as f:
        f.write(png)
    page = opener.open(f"{base}/selfadmin?r={rid}&d=approve").read().decode()
    assert "Site (seen by the host): rec.us" in page and f"selfadmin/shot?id={rid}" in page
    assert "Always allow" not in page and "there is no “always”" in page
    r = opener.open(f"{base}/selfadmin/shot?id={rid}")
    assert r.headers["Content-Type"] == "image/png" and r.read() == png
    assert "img-src 'self'" in r.headers["Content-Security-Policy"]
    for bad in ("../x", "a" * 20):
        try:
            opener.open(f"{base}/selfadmin/shot?id={bad}")
            raise AssertionError("served")
        except urllib.error.HTTPError as e:
            assert e.code == 404
