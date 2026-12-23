# SPDX-License-Identifier: AGPL-3.0-only
"""Conformance suite for password managers (docs/LOGIN_PROVIDERS.md).

Every provider in `selfadmin/vaults/REGISTRY` runs the same tests against a fake of its own
command-line tool (`tests/fixtures/fake-pass-cli`) holding the same
TEST world: two logins in the allowed vault (one with a one-time code), and one login for the
same site in ANOTHER vault/collection/folder that the account can also see.

A provider is listed as supported only when it has a harness here and passes:
  * listing: only the allowed vault's logins, with ids, addresses as stored, masked user names,
    "has a code" flags, and nothing else (no password, no site decided by the provider);
  * credentials: the right values and the current one-time code, in an object that cannot be
    printed, formatted, pickled, copied or JSON-encoded;
  * not signed in, unknown vault, unknown item: the typed errors;
  * restriction: an item outside the allowed vault is never returned, whatever its id;
  * no secret (vault values, tokens, session keys, master password) in any exception, its
    traceback, the log, the process's output, the tool's argument list, the index on disk,
    the audit log, the service's results or any file it writes, even when the tool itself
    prints every secret it knows to stderr;
  * the tool's environment is built from nothing (PATH, HOME, the provider's own variables).
"""
import copy
import json
import logging
import os
import pickle
import sys
import time
import traceback

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from test_selfadmin import audit_text, decide, env, everything_written, send  # noqa: E402,F401
from test_logins import PSL, FakeBrowser  # noqa: E402
from selfadmin import approval, domains, logins, passvault, store, vaults  # noqa: E402
from selfadmin.vaults import base  # noqa: E402

FIX = os.path.join(ROOT, "tests", "fixtures")
REC = {"title": "Rec", "urls": ["https://www.rec.us/"], "username": "tester.person@example.org",
       "password": "Test-Passw0rd-for-rec", "totp_secret": "JBSWY3DPEHPK3PXP"}
SHOP = {"title": "Shop", "urls": ["shop.co.uk"], "username": "other-user", "password": "Other-Secret-Pass"}
OUTSIDE = {"title": "Rec elsewhere", "urls": ["https://www.rec.us/"], "username": "outside.user@example.org",
           "password": "Outside-Secret-Pass", "totp_secret": "GEZDGNBVGY3TQOJQ"}
VALUES = [REC["username"], REC["password"], REC["totp_secret"], SHOP["password"], OUTSIDE["username"],
          OUTSIDE["password"], OUTSIDE["totp_secret"]]


# ----------------------------------------------------------------------------- harnesses

class Harness:
    """Writes the TEST world for one provider's fake tool and knows its ids and extra secrets."""
    name = ""
    variant = ""
    extra_secrets: tuple = ()

    def __init__(self, monkeypatch):
        self.mp = monkeypatch
        self.dir = os.path.normpath(passvault.logins_dir())
        os.makedirs(self.dir, mode=0o700, exist_ok=True)

    def ids(self) -> dict:
        raise NotImplementedError

    def write(self, signed_in=True, noisy=False):
        raise NotImplementedError

    def calls(self) -> str:
        try:
            with open(self.calls_path()) as f:
                return f.read()
        except OSError:
            return ""

    def calls_path(self) -> str:
        return os.path.join(self.dir, "fake-calls.log")

    def fixtures(self) -> list:
        """Files the test itself wrote (holding test secrets on purpose)."""
        return []

    def secrets(self) -> list:
        return VALUES + list(self.extra_secrets)


class ProtonHarness(Harness):
    name = "protonpass"
    extra_secrets = ("pst_conformance_token::key",)

    def __init__(self, mp):
        super().__init__(mp)
        mp.setenv("LOGINS_PROVIDER", "protonpass")
        mp.setenv("LOGINS_PASS_CLI", os.path.join(FIX, "fake-pass-cli"))

    def ids(self):
        return {"rec": "s1:i1", "shop": "s1:i2", "outside": "s2:i3"}

    def write(self, signed_in=True, noisy=False):
        items = [{"id": "i1", "share_id": "s1", **REC}, {"id": "i2", "share_id": "s1", **SHOP},
                 {"id": "i3", "share_id": "s2", "vault": "Other", **OUTSIDE}]
        with open(os.path.join(self.dir, "fake-vault.json"), "w") as f:
            json.dump({"vault": "Bot", "pat": self.extra_secrets[0], "noisy": noisy, "items": items}, f)
        pat = os.path.join(self.dir, "pat")
        if signed_in:
            with open(pat, "w") as f:
                f.write(self.extra_secrets[0])
        else:
            base.remove(pat)
            base.remove(os.path.join(self.dir, "pass-cli", "fake-session"))

    def fixtures(self):
        return [os.path.join(self.dir, n) for n in ("fake-vault.json", "pat")]


def test_proton_hyphenated_ids_do_not_interrupt_site_index(env, monkeypatch):
    harness = ProtonHarness(monkeypatch)
    harness.write()
    path = harness.fixtures()[0]
    with open(path) as f:
        data = json.load(f)
    data["items"][0].update(share_id="-share", id="-login")
    with open(path, "w") as f:
        json.dump(data, f)
    sites = P().list_sites("Bot")
    assert [site["item_id"] for site in sites] == ["-share:-login", "s1:i2"]
    assert sites[0]["urls"] == REC["urls"]


class FakeHarness(Harness):
    name = "fake"

    def __init__(self, mp):
        super().__init__(mp)
        mp.setenv("LOGINS_PROVIDER", "fake")

    def ids(self):
        return {"rec": "r1", "shop": "r2", "outside": "r3"}

    def write(self, signed_in=True, noisy=False):
        with open(os.path.join(self.dir, "fake-provider.json"), "w") as f:
            json.dump({"signed_in": signed_in, "account": "tester@example.org",
                       "vaults": {"Bot": [{"id": "r1", **REC}, {"id": "r2", **SHOP}],
                                  "Other": [{"id": "r3", **OUTSIDE}]}}, f)

    def fixtures(self):
        return [os.path.join(self.dir, "fake-provider.json")]


HARNESSES = [ProtonHarness, FakeHarness]


@pytest.fixture(params=HARNESSES, ids=lambda h: h.name + (f"-{h.variant}" if h.variant else ""))
def h(request, env, monkeypatch):
    monkeypatch.setattr(domains, "suffixes", lambda path=None: PSL)
    harness = request.param(monkeypatch)
    harness.write()
    harness.env = env
    return harness


def P():
    return vaults.get()


def codes_now(secret):
    step = int(time.time() // 30)
    return {approval.totp(secret, s) for s in (step - 1, step, step + 1)}


def leaks(text, harness):
    return [s for s in harness.secrets() if s and s in str(text)]


# ----------------------------------------------------------------------------- the registry

def test_every_registered_provider_has_a_conformance_harness():
    assert set(vaults.REGISTRY) <= {hc.name for hc in HARNESSES}
    assert vaults.DEFAULT == "protonpass" and "fake" not in vaults.names() and "fake" in vaults.names(True)


@pytest.mark.parametrize("name", sorted(vaults.REGISTRY))
def test_each_provider_declares_the_interface(name):
    cls = vaults.provider_class(name)
    assert issubclass(cls, base.Provider) and cls.name == name and cls.title
    assert isinstance(cls.capabilities, base.Capabilities) and cls.capabilities.restriction
    assert cls.test_only or (cls.setup_steps and all(k.startswith("LOGINS_") for k, _q, _d in cls.questions))


def test_an_unknown_provider_is_a_typed_error(monkeypatch):
    monkeypatch.setenv("LOGINS_PROVIDER", "keepass-not-yet")
    with pytest.raises(vaults.NotAvailable):
        vaults.get()


def test_a_removed_provider_says_so_and_points_at_an_add_on(monkeypatch):
    monkeypatch.setenv("LOGINS_PROVIDER", "bitwarden")       # an instance.env written before it was removed
    with pytest.raises(vaults.NotAvailable, match="Bitwarden was removed.*add-on"):
        vaults.get()
    assert "bitwarden" not in vaults.REGISTRY and "bitwarden" not in vaults.names(True)


def test_the_assistant_cannot_choose_the_password_manager():
    from selfadmin import verbs
    assert not [k for k in verbs.SETTINGS if k.startswith("LOGINS")]


# ----------------------------------------------------------------------------- conformance

def test_the_tool_is_available(h):
    a = P().available()
    assert a.ok and a.version, a


def test_signed_in_status_names_the_vault_and_masks_the_account(h):
    P().list_sites("Bot")           # a Proton token signs in on first use; status itself changes nothing
    st = P().status()
    assert st.signed_in and st.vault == "Bot"
    assert not leaks(repr(st), h)


def test_not_signed_in_is_a_typed_error(h):
    h.write(signed_in=False)
    p = P()
    assert not p.status().signed_in
    with pytest.raises(vaults.NotSignedIn):
        p.list_sites("Bot")
    with pytest.raises(vaults.NotSignedIn):
        p.get_credentials("Bot", h.ids()["rec"])


def test_listing_returns_only_the_vault_s_logins_and_no_values(h):
    sites = P().list_sites("Bot")
    by_id = {s["item_id"]: s for s in sites}
    ids = h.ids()
    assert set(by_id) == {ids["rec"], ids["shop"]}
    for s in sites:
        assert set(s) == base.SITE_KEYS                         # no "sites": domains are decided in shared code
    assert by_id[ids["rec"]]["urls"] == REC["urls"] and by_id[ids["shop"]]["urls"] == SHOP["urls"]
    assert by_id[ids["rec"]]["username_masked"] == "t***@e***.org" and by_id[ids["rec"]]["has_totp"] is True
    assert by_id[ids["shop"]]["has_totp"] is False
    assert not leaks(json.dumps(sites), h)


def test_credentials_and_the_current_code(h):
    p = P()
    c = p.get_credentials("Bot", h.ids()["rec"])
    assert (c.username, c.password) == (REC["username"], REC["password"])
    assert c.totp in codes_now(REC["totp_secret"])
    assert p.totp_now("Bot", h.ids()["rec"]) in codes_now(REC["totp_secret"])
    s = p.get_credentials("Bot", h.ids()["shop"])
    assert (s.password, s.totp) == (SHOP["password"], "")
    assert c.fill() == {"username": REC["username"], "password": REC["password"], "totp": c.totp}


def test_credentials_cannot_be_printed_serialised_or_copied(h, caplog):
    c = P().get_credentials("Bot", h.ids()["rec"])
    shown = [repr(c), str(c), f"{c}", f"{c!r}", "%s" % c, format(c, ">40"), repr([c]), repr({"c": c})]
    assert not leaks("".join(shown), h)
    for fn in (pickle.dumps, copy.copy, copy.deepcopy, json.dumps):
        with pytest.raises(TypeError):
            fn(c)
    with pytest.raises(TypeError):
        vars(c)
    with pytest.raises(AttributeError):
        c.password = "x"
    logging.getLogger("test").warning("credentials: %s %r", c, c)
    assert not leaks(caplog.text, h)
    c.clear()
    assert (c.username, c.password, c.totp) == ("", "", "")


@pytest.mark.parametrize("which", ["outside", "../i1", "", "s1:../../x", "nope", "a b", "r3", "s2:i3",
                                   "a0000000-0000-4000-8000-000000000003"])
def test_an_item_outside_the_vault_is_never_returned(h, which):
    p = P()
    item = h.ids().get(which, which)
    with pytest.raises(vaults.ItemNotFound) as e:
        p.get_credentials("Bot", item)
    with pytest.raises(vaults.ItemNotFound):
        p.totp_now("Bot", item)
    assert not leaks(str(e.value), h)
    assert item not in {s["item_id"] for s in p.list_sites("Bot")}


def test_an_unknown_vault_is_a_typed_error(h):
    with pytest.raises(vaults.VaultNotFound):
        P().list_sites("Not-Shared")
    with pytest.raises((vaults.VaultNotFound, vaults.ItemNotFound)):
        P().get_credentials("Not-Shared", h.ids()["rec"])


def _exc_text(e):
    return "".join(traceback.format_exception(type(e), e, e.__traceback__)) + repr(e.args)


def test_no_secret_in_errors_logs_output_or_argv_even_from_a_noisy_tool(h, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    h.write(noisy=True)
    p = P()
    seen = []
    for call in (lambda: p.list_sites("Bot"), lambda: p.get_credentials("Bot", h.ids()["rec"]),
                 lambda: p.list_sites("Not-Shared"), lambda: p.get_credentials("Bot", h.ids()["outside"]),
                 lambda: p.get_credentials("Bot", "zz-missing"), lambda: p.status(), lambda: p.available()):
        try:
            seen.append(repr(call()))
        except vaults.ProviderError as e:
            assert e.__cause__ is None and (e.__context__ is None or e.__suppress_context__)
            seen.append(_exc_text(e))
    h.write(signed_in=False, noisy=True)
    for call in (lambda: p.list_sites("Bot"), lambda: p.get_credentials("Bot", h.ids()["rec"])):
        with pytest.raises(vaults.NotSignedIn) as e:
            call()
        assert e.value.__cause__ is None and (e.value.__context__ is None or e.value.__suppress_context__)
        seen.append(_exc_text(e.value))
    out, err = capfd.readouterr()
    assert not leaks("\n".join(seen), h)
    assert not leaks(out + err, h), "the tool's stderr reached this process's output"
    assert not leaks(caplog.text, h)
    assert not leaks(h.calls(), h), "a secret was passed in the tool's argument list"


def test_the_tool_runs_in_an_environment_built_from_nothing(h, monkeypatch):
    seen = []
    real = base.subprocess.run

    def spy(argv, **kw):
        seen.append(dict(kw.get("env") or {}))
        return real(argv, **kw)
    monkeypatch.setattr(base.subprocess, "run", spy)
    monkeypatch.setenv("UNRELATED_HOST_SECRET", "do-not-pass-me")
    p = P()
    p.list_sites("Bot")
    p.get_credentials("Bot", h.ids()["rec"])
    for e in seen:
        assert "UNRELATED_HOST_SECRET" not in e and set(e) >= {"PATH", "HOME"}
        assert set(e) <= {"PATH", "HOME", "NO_COLOR", "LANG", "PROTON_PASS_SESSION_DIR", "PROTON_PASS_KEY_PROVIDER",
                          "PROTON_PASS_DISABLE_TELEMETRY", "PASS_LOG_LEVEL", "PROTON_PASS_PERSONAL_ACCESS_TOKEN"}
    for key in ("PROTON_PASS_PERSONAL_ACCESS_TOKEN",):
        assert key not in os.environ


# ----------------------------------------------------------------------------- through the service

@pytest.fixture
def served(h, monkeypatch):
    monkeypatch.setenv("LOGINS", "on")
    fb = FakeBrowser()
    monkeypatch.setattr(logins.browser, "run", fb)
    h.env.fb = fb
    return h


def written(h):
    text = everything_written(h.env.tmp)
    for path in h.fixtures():
        try:
            with open(path) as f:
                text = text.replace(f.read(), "")
        except OSError:
            pass
    try:
        text = text.replace(h.calls(), "")      # checked on its own above
    except OSError:
        pass
    return text


def test_the_shared_index_decides_sites_and_keeps_no_values(served):
    items = passvault.index(fresh=True)
    assert sorted(tuple(i["sites"]) for i in items) == [("rec.us",), ("shop.co.uk",)]
    saved = store.load_json(os.path.join(passvault.logins_dir(), "index.json"), {})
    assert saved["provider"] == served.name and saved["vault"] == "Bot"
    assert not leaks(json.dumps(saved), served)


def test_a_login_through_the_service_fills_the_vault_s_values_and_writes_none(served):
    o = served.env
    rid, r = send(o, "login", {"origin": "https://www.rec.us"})
    assert r["state"] == "pending"
    r = decide(o, rid)
    assert r["state"] == "done", r
    [cmd] = o.fb.ops("login")
    assert (cmd["username"], cmd["password"]) == (REC["username"], REC["password"])
    assert cmd["totp"] in codes_now(REC["totp_secret"])
    _, sites = send(o, "logins.sites")
    blob = written(served) + json.dumps(r) + json.dumps(sites) + audit_text()
    assert not leaks(blob, served) and cmd["totp"] not in blob
    assert "site=rec.us result=logged_in" in audit_text()


def test_the_site_list_holds_only_the_vault_s_logins(served):
    o = served.env
    _, r = send(o, "logins.sites")
    assert r["state"] == "done" and len(r["data"]["sites"]) == 2          # the outside rec.us is not there


def test_the_service_says_why_when_the_host_is_not_signed_in(served):
    served.write(signed_in=False)
    _, r = send(served.env, "login", {"origin": "https://www.rec.us"})
    assert r["state"] == "failed" and not served.env.fb.ops("login")
    assert not leaks(json.dumps(r), served)


def test_error_messages_are_one_printable_line():
    e = vaults.ProviderError("bad\nthing\x1b[31m" + "x" * 500)
    assert "\n" not in str(e) and "\x1b" not in str(e) and len(str(e)) <= 300


def test_a_code_is_read_only_where_the_index_says_the_item_has_one(served):
    rec = served.ids()["rec"]
    assert passvault.secrets_for({"item": rec, "totp": True}).totp in codes_now(REC["totp_secret"])
    assert passvault.secrets_for({"item": rec, "totp": False}).totp == ""


def test_values_echoed_back_by_the_filler_are_redacted_from_the_result(served):
    o = served.env
    o.fb.login_answer = {"ok": True, "why": "logged_in", "steps": [f"typed {REC['password']} for {REC['username']}"]}
    rid, _ = send(o, "login", {"origin": "https://www.rec.us"})
    r = decide(o, rid)
    assert r["state"] == "done" and o.fb.ops("login")
    assert not leaks(json.dumps(r) + written(served), served)
