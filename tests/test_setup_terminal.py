# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/setup_terminal.py: the setup page's questions, progress and done screen in a terminal.

Every question runs against a scripted terminal (the lines a person types, in order); nothing reaches a
network, a provider or systemd."""
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("setup_terminal_t", os.path.join(ROOT, "scripts", "setup_terminal.py"))
T = importlib.util.module_from_spec(spec)
spec.loader.exec_module(T)

ANTHROPIC = "sk-ant-api03-" + "a" * 40
ANTHROPIC2 = "sk-ant-api03-" + "b" * 40
OPENAI = "sk-proj-" + "c" * 40
PUBLIC_IP = "203.0.113.7"          # TEST-NET-3: ipaddress says it is not global; the tests use a global one
GLOBAL_IP = "93.184.216.34"   # example.com: a global address that belongs to no one here
ZONES = {"Europe/Berlin", "America/New_York", "UTC", "Etc/UTC", "Europe/London", "Asia/Tokyo"}


class Script(T.Term):
    """A terminal whose typed lines come from `lines`; everything asked and shown is kept in `seen`."""

    def __init__(self, lines):
        self.lines = list(lines)
        self.seen: list[str] = []
        self.prompts: list[str] = []
        self.hidden_prompts: list[str] = []
        super().__init__(read=self._read, secret=self._secret, write=self.seen.append)

    def _next(self, prompt):
        self.prompts.append(prompt)
        if not self.lines:
            raise AssertionError("asked more than scripted: " + prompt)
        return self.lines.pop(0)

    def _read(self, prompt):
        return self._next(prompt)

    def _secret(self, prompt):
        self.hidden_prompts.append(prompt)
        return self._next(prompt)

    @property
    def text(self):
        return "\n".join(self.seen + self.prompts)

    @property
    def flat(self):
        """What was shown, its lines wrapped back together: one space between words."""
        return " ".join(self.text.split())


class FakeNet:
    def __init__(self, local=GLOBAL_IP, public=GLOBAL_IP, dns=None):
        self.local, self.public, self.dns = local, public, dns or {}
        self.lookups = []

    def local_ip(self):
        return self.local

    def public_ip(self):
        return self.public

    def resolve(self, name):
        self.lookups.append(name)
        seq = self.dns.get(name, [set()])
        return seq.pop(0) if len(seq) > 1 else seq[0]


def http_by_key(statuses):
    """An http(url, headers) that answers per key: {key: status}; the key is read from the headers."""
    calls = []

    def http(url, headers):
        key = headers.get("x-api-key") or headers.get("Authorization", "").removeprefix("Bearer ")
        calls.append((url, key))
        return statuses.get(key, 200)
    http.calls = calls
    return http


class Deps:
    def __init__(self, http=None, net=None, backup=None, tz="Etc/UTC"):
        self.http = http or http_by_key({})
        self.net = net or FakeNet()
        self.backup = backup
        self.detect_tz = lambda: tz
        self.zones = lambda: ZONES
        self.runs = []
        self.run = self._run
        self.now = 1_000_000.0
        self.clock = lambda: self.now
        self.sleeps = 0
        self.sleep = self._sleep
        self.on_sleep = None
        self.backup_key = lambda: ("", None)
        self.ssh = None

    def _run(self, argv):
        self.runs.append(argv)
        return 0, ""

    def _sleep(self, s):
        self.sleeps += 1
        self.now += s
        if self.on_sleep:
            self.on_sleep()


# ============================================================================ pure checks

@pytest.mark.parametrize("text,ok", [("Alex Example", True), ("", False), ("  ", False), ("Alex, Ex", False),
                                     ("A=B", False), ("Al$ex", False), ("Al\\ex", False), ('A"x', False),
                                     ("Алекс Пример", True), ("Ann\x07", False)])
def test_name_check(text, ok):
    assert (T.name_problem(text) is None) is ok


@pytest.mark.parametrize("typed,zone", [("Europe/Berlin", "Europe/Berlin"), ("europe/berlin", "Europe/Berlin"),
                                        ("Berlin", "Europe/Berlin"), ("new york", "America/New_York"),
                                        ("UTC", "UTC"), ("Mars/Olympus", None), ("Berlin; rm", None), ("", None)])
def test_time_zone_resolves_names_and_cities(typed, zone):
    assert T.tz_resolve(typed, ZONES) == zone


def test_time_zone_without_zone_data_takes_a_region_name_only():
    assert T.tz_resolve("Europe/Berlin", set()) == "Europe/Berlin"
    assert T.tz_resolve("Berlin", set()) is None


@pytest.mark.parametrize("choice,key,ok", [
    ("anthropic-key", ANTHROPIC, True), ("anthropic-key", OPENAI, False), ("anthropic-key", "sk-ant-short", False),
    ("openai-key", OPENAI, True), ("openai-key", "pk-" + "a" * 30, False), ("openai-key", "sk-a b" + "c" * 30, False)])
def test_key_shapes_are_the_pages(choice, key, ok):
    assert (T.key_problem(choice, key) is None) is ok


def test_the_key_shapes_equal_the_setup_page():
    page = open(os.path.join(ROOT, "setup", "src", "ai.js"), encoding="utf-8").read()
    assert "^sk-ant-[A-Za-z0-9_-]{20,}$" in page and T.KEY_RE["anthropic-key"].pattern == "sk-ant-[A-Za-z0-9_-]{20,}"
    assert "^sk-[A-Za-z0-9_-]{20,}$" in page and T.KEY_RE["openai-key"].pattern == "sk-[A-Za-z0-9_-]{20,}"
    for choice, title in T.AI_TITLES.items():
        assert f"'{choice}': '{title}'" in page
    assert T.AI_WARNING in page


@pytest.mark.parametrize("status,verdict", [(200, "ok"), (204, "ok"), (401, "refused"), (403, "refused"),
                                            (0, "unknown"), (500, "unknown"), (429, "unknown")])
def test_key_check_verdicts(status, verdict):
    assert T.check_key("anthropic-key", ANTHROPIC, lambda url, h: status) == verdict


def test_key_check_sends_the_key_in_a_header_to_the_provider_only():
    http = http_by_key({})
    T.check_key("anthropic-key", ANTHROPIC, http)
    T.check_key("openai-key", OPENAI, http)
    assert http.calls == [("https://api.anthropic.com/v1/models", ANTHROPIC), ("https://api.openai.com/v1/models", OPENAI)]


@pytest.mark.parametrize("name,kind,value,ok", [
    ("WHATSAPP_DECRYPTION_KEY", "digits64", "1" * 64, True), ("WHATSAPP_DECRYPTION_KEY", "digits64", "1" * 63, False),
    ("TG_API_ID", "number", "12345", True), ("TG_API_ID", "number", "12a", False),
    ("SERPAPI_KEY", "", "abc_DEF.1:2/3+4=5-6", True), ("SERPAPI_KEY", "", "has space", False),
    ("SERPAPI_KEY", "", "x" * 513, False)])
def test_feature_key_checks(name, kind, value, ok):
    assert (T.feature_problem(name, kind, value) is None) is ok


def test_the_whatsapp_key_may_be_typed_in_groups():
    assert T.feature_value("digits64", " 1234 5678-" + "0" * 56 + " ") == "12345678" + "0" * 56
    assert T.feature_value("", " a b ") == "a b"


def test_the_feature_keys_are_the_servers():
    asked = {k[0] for _, _, keys in T.KEY_GROUPS for k in keys}
    # not offered (keys.js KEYS_NOT_ASKED), and the page's list of services to finish in the app (no key at all)
    assert asked == set(T.status_mod.FEATURE_KEYS) - {"FIREFLIES_API_KEY", T.status_mod.CONNECT_KEY} - set(T.status_mod.BACKUP_KEYS)


@pytest.mark.parametrize("text,ok", [("suslik.example.com", True), ("a.b.co", True), ("https://x.example.com", False),
                                     ("x.example.com/path", False), ("localhost", False), ("abc-1-2-3-4.sslip.io", False),
                                     ("-bad.example.com", False), ("x..example.com", False)])
def test_domain_check(text, ok):
    assert (T.domain_problem(text) is None) is ok


@pytest.mark.parametrize("ip,public", [("93.184.216.34", True), ("10.0.0.5", False), ("192.168.1.2", False),
                                       ("172.16.0.1", False), ("100.64.0.1", False), ("127.0.0.1", False),
                                       ("", False), ("nonsense", False), ("2a01:4f8::1", False)])
def test_public_addresses(ip, public):
    assert T.is_public(ip) is public


def test_the_automatic_address_is_setup_boots():
    boot = open(os.path.join(ROOT, "scripts", "setup_boot.py"), encoding="utf-8").read()
    assert 'return f"{prefix}-{dashed}.sslip.io"' in boot
    assert T.sslip_name("93.184.216.34", "abcdef") == "abcdef-93-184-216-34.sslip.io"
    assert re.fullmatch(r"[a-z2-7]{6}", T.new_prefix())
    assert re.fullmatch(r"[A-Z2-7]{52}", T.new_code())


def test_ports_in_use_names_the_program_and_skips_suslik_own_proxy():
    listing = ('LISTEN 0 511 0.0.0.0:80 0.0.0.0:* users:(("nginx",pid=1,fd=6))\n'
               'LISTEN 0 4096 0.0.0.0:443 0.0.0.0:* users:(("docker-proxy",pid=2,fd=4))\n'
               'LISTEN 0 4096 0.0.0.0:8080 0.0.0.0:* users:(("x",pid=3,fd=4))\n')
    assert T.ports_in_use(lambda argv: listing) == ["80: nginx"]
    assert T.ports_in_use(lambda argv: "") == []


def test_detect_tz_order():
    assert T.detect_tz(lambda argv: "Europe/Berlin\n") == "Europe/Berlin"
    assert T.detect_tz(lambda argv: "bad zone!") in ("", T.detect_tz(lambda argv: ""))


def test_public_ip_discovery_takes_only_a_public_address():
    assert T.discover_public_ipv4(lambda url: "93.184.216.34\n") == "93.184.216.34"
    assert T.discover_public_ipv4(lambda url: "10.0.0.1") == ""
    assert T.discover_public_ipv4(lambda url: "<html>") == ""


# ============================================================================ the AI question

def test_subscription_is_the_default_and_asks_for_no_key():
    term = Script(["", ""])                     # choice: Enter; optional OpenAI key: Enter
    answers = {}
    T.ask_ai(term, http_by_key({}), answers)
    assert answers == {"AI_PROVIDER": "claude-subscription"}
    assert "(recommended)" in term.text and T.AI_WARNING in term.flat
    assert term.hidden_prompts == ["  OpenAI API key (Enter to skip): "]


def test_anthropic_key_is_checked_for_shape_then_with_anthropic():
    http = http_by_key({ANTHROPIC: 401})
    term = Script(["2", "not-a-key", ANTHROPIC, ANTHROPIC2, "abc", "50"])
    answers = {}
    T.ask_ai(term, http, answers)
    assert answers == {"AI_PROVIDER": "anthropic-key", "ANTHROPIC_API_KEY": ANTHROPIC2, "AI_MONTHLY_LIMIT_USD": "50"}
    assert "That doesn't look like an Anthropic API key: those start with sk-ant-." in term.flat
    assert "Anthropic refused this key" in term.text
    assert "Enter whole US dollars, for example 50." in term.text
    assert [k for _, k in http.calls] == [ANTHROPIC, ANTHROPIC2]
    assert ANTHROPIC not in "\n".join(term.seen) and ANTHROPIC2 not in "\n".join(term.seen)      # never echoed
    assert all("API key" not in p or p in term.hidden_prompts for p in term.prompts if "Paste" in p)


def test_a_key_that_cannot_be_checked_is_kept_with_a_note():
    term = Script(["3", OPENAI, "", ""])        # choice, key, keep it: Enter, limit: Enter
    answers = {}
    T.ask_ai(term, lambda url, h: 0, answers)
    assert answers == {"AI_PROVIDER": "openai-key", "OPENAI_API_KEY": OPENAI}
    # says what happens next: tried again, a refusal asks again, no answer finishes anyway and says so
    assert "OpenAI did not answer, so the key could not be checked now." in term.flat
    assert "setup tries it again when it starts the assistant" in term.flat
    assert "If OpenAI refuses it then, setup asks you for a new key." in term.flat
    assert "setup finishes anyway and says so" in term.flat
    assert "Keep this key and go on? [Y/n]:" in term.prompts[2]


def test_an_unchecked_key_can_be_replaced_at_once():
    http = http_by_key({OPENAI: 0})
    other = "sk-proj-" + "d" * 40
    term = Script(["3", OPENAI, "n", other, ""])
    answers = {}
    T.ask_ai(term, http, answers)
    assert answers == {"AI_PROVIDER": "openai-key", "OPENAI_API_KEY": other}
    assert [k for _, k in http.calls] == [OPENAI, other]


def test_an_optional_key_that_cannot_be_checked_says_where_to_fix_it():
    term = Script(["", OPENAI, ""])
    answers = {}
    T.ask_ai(term, lambda url, h: 0, answers)
    assert answers["OPENAI_API_KEY"] == OPENAI
    assert "Settings ▸ Secrets" in term.flat and "when it starts the assistant" not in term.flat


def test_optional_openai_key_refused_then_skipped():
    term = Script(["1", OPENAI, "n"])
    answers = {}
    T.ask_ai(term, http_by_key({OPENAI: 401}), answers)
    assert answers == {"AI_PROVIDER": "claude-subscription"}


def test_switching_choice_drops_the_other_key():
    term = Script(["2", ANTHROPIC, ""])
    answers = {"AI_PROVIDER": "openai-key", "OPENAI_API_KEY": OPENAI, "AI_MONTHLY_LIMIT_USD": "9"}
    T.ask_ai(term, http_by_key({}), answers)
    assert "OPENAI_API_KEY" not in answers and answers["AI_MONTHLY_LIMIT_USD"] == "9"       # Enter keeps the limit


@pytest.mark.parametrize("typed", ["0", "4", "x"])
def test_choice_must_be_one_of_the_numbers(typed):
    term = Script([typed, "1", ""])
    answers = {}
    T.ask_ai(term, http_by_key({}), answers)
    assert "Type a number from 1 to 3." in term.text and answers["AI_PROVIDER"] == "claude-subscription"


# ============================================================================ you

def test_name_and_utc_server_asks_for_the_owners_zone():
    term = Script(["", "Alex, Example", "Alex Example", "berlin"])
    answers = {}
    T.ask_you(term, answers, "Etc/UTC", ZONES)
    assert answers == {"OWNER_NAME": "Alex Example", "OWNER_TZ": "Europe/Berlin"}
    assert "Type your name." in term.text and "This server's clock is set to UTC" in term.text


def test_detected_zone_is_the_default():
    term = Script(["Alex Example", ""])
    answers = {}
    T.ask_you(term, answers, "Asia/Tokyo", ZONES)
    assert answers["OWNER_TZ"] == "Asia/Tokyo" and "[Asia/Tokyo]" in term.text and "UTC" not in term.text


def test_unknown_zone_is_asked_again():
    term = Script(["Alex Example", "Mars/Base", "Europe/London"])
    answers = {}
    T.ask_you(term, answers, "Asia/Tokyo", ZONES)
    assert answers["OWNER_TZ"] == "Europe/London" and "Use a time zone name like Europe/Berlin" in term.text


# ============================================================================ the address

def test_public_server_gets_the_automatic_address():
    term = Script([""])
    answers = {}
    T.ask_address(term, answers, FakeNet())
    prefix = answers["SUSLIK_NAME_PREFIX"]
    assert "SUSLIK_PUBLIC_NAME" not in answers                 # setup_boot names it from the prefix and the address
    assert answers["_ADDRESS"] == f"{prefix}-93-184-216-34.sslip.io"
    assert f"https://{prefix}-93-184-216-34.sslip.io" in term.text
    assert "Ports 80 and 443 must be open" in term.text


def test_own_domain_is_checked_in_dns_until_it_points_here():
    net = FakeNet(dns={"suslik.example.com": [set(), {"1.1.1.1"}, {GLOBAL_IP}]})
    term = Script(["Suslik.Example.com.", "", ""])
    answers = {"SUSLIK_NAME_PREFIX": "abcdef"}
    T.ask_address(term, answers, net)
    assert answers["SUSLIK_PUBLIC_NAME"] == "suslik.example.com"
    assert f"suslik.example.com  A  {GLOBAL_IP}" in term.text
    assert net.lookups == ["suslik.example.com"] * 3


def test_own_domain_can_be_given_up_for_the_automatic_one():
    term = Script(["suslik.example.com", "auto"])
    answers = {"SUSLIK_NAME_PREFIX": "abcdef"}
    T.ask_address(term, answers, FakeNet())
    assert "SUSLIK_PUBLIC_NAME" not in answers and answers["_ADDRESS"] == "abcdef-93-184-216-34.sslip.io"


def test_behind_nat_names_the_public_address_and_the_ports_to_forward():
    term = Script(["", "", "y"])
    answers = {"SUSLIK_NAME_PREFIX": "abcdef"}
    T.ask_address(term, answers, FakeNet(local="192.168.1.20", public=GLOBAL_IP))
    assert answers["SUSLIK_PUBLIC_NAME"] == "abcdef-93-184-216-34.sslip.io"
    assert f"{GLOBAL_IP} port 80   ->  192.168.1.20 port 80   (TCP)" in term.text
    assert f"{GLOBAL_IP} port 443  ->  192.168.1.20 port 443  (TCP)" in term.text


def test_behind_nat_without_discovery_asks_for_the_address():
    term = Script(["10.1.1.1", GLOBAL_IP, "", "y"])
    answers = {}
    T.ask_address(term, answers, FakeNet(local="10.0.0.2", public=""))
    assert answers["SUSLIK_PUBLIC_NAME"].endswith("-93-184-216-34.sslip.io")
    assert "Type a public IPv4 address" in term.text


def test_behind_nat_ports_not_forwarded_stops():
    term = Script(["", "", "n"])
    with pytest.raises(T.Quit, match="Forward ports 80 and 443"):
        T.ask_address(term, {}, FakeNet(local="192.168.1.20", public=GLOBAL_IP))


# ============================================================================ backups (the shared backup setup)

BD = importlib.util.module_from_spec(importlib.util.spec_from_file_location("bd_t", os.path.join(ROOT, "scripts", "backup_dest.py")))
BD.__spec__.loader.exec_module(BD) if BD.__spec__ else None


class FakeDest:
    """scripts/backup_dest.py with its parse and shown_name, and a check() that answers from a list."""
    KEYS, SKIP, Problem, parse, shown_name = BD.KEYS, BD.SKIP, BD.Problem, staticmethod(BD.parse), staticmethod(BD.shown_name)

    def __init__(self, problems):
        self.problems = list(problems)
        self.checked = []

    def check(self, d):
        self.checked.append(d)
        p = self.problems.pop(0) if self.problems else None
        if p:
            raise BD.Problem(*p)
        if not d.bucket:
            d.bucket = "suslik-backup-made12345"
        return d


def test_the_backup_keys_are_the_setup_drivers():
    assert set(BD.KEYS) <= set(T.status_mod.BACKUP_KEYS) and BD.SKIP == "BACKUP"


def test_hetzner_backups_are_checked_and_the_made_bucket_is_kept():
    backup = FakeDest([("refused", "The storage refused the keys.")])
    term = Script(["", "2", "", "AKID1", "secret-one",          # hetzner, Nuremberg, new bucket: refused
                   "y", "", "", "", "AKID1", "secret-two"])      # again: hetzner, fsn1
    answers = {}
    T.ask_backups(term, answers, backup)
    assert backup.checked[0].host == "nbg1.your-objectstorage.com"
    assert answers["BACKUP_S3_ENDPOINT"] == "fsn1.your-objectstorage.com"
    assert answers["BACKUP_S3_BUCKET"] == "suslik-backup-made12345"            # the driver must not make a second one
    assert answers["BACKUP_S3_SECRET_KEY"] == "secret-two" and "BACKUP" not in answers
    assert "The storage refused the keys." in term.flat and "Hetzner Object Storage, bucket suslik-backup-made12345" in term.flat
    assert "secret-one" not in "\n".join(term.seen) and "  Secret key (typed hidden): " in term.hidden_prompts


def test_digitalocean_region_is_checked():
    term = Script(["2", "mars1", "ams3", "my-bucket", "AKID1", "secret-xyz"])
    answers = {}
    T.ask_backups(term, answers, FakeDest([]))
    assert answers["BACKUP_S3_ENDPOINT"] == "ams3.digitaloceanspaces.com" and answers["BACKUP_S3_BUCKET"] == "my-bucket"
    assert "Type one of the regions listed." in term.text


def test_another_storage_needs_a_bucket_and_a_good_endpoint():
    term = Script(["3", "http://s3.example.com", "bk1", "AKID1", "secret-xyz",
                   "y", "3", "s3.example.com", "bk1", "AKID1", "secret-xyz"])
    answers = {}
    T.ask_backups(term, answers, FakeDest([]))
    assert answers["BACKUP_S3_ENDPOINT"] == "s3.example.com" and answers["BACKUP_S3_BUCKET"] == "bk1"
    assert "The address is a host name" in term.text                         # backup_dest.parse's own words


def test_skipping_backups_warns_and_says_skip():
    term = Script(["4"])
    answers = {"BACKUP_S3_BUCKET": "x"}
    T.ask_backups(term, answers, FakeDest([]))
    assert answers == {"_BACKUP_KIND": "none", "BACKUP": "skip"}
    assert "if it is lost, your notes and memory" in term.flat


def test_giving_up_on_a_bucket_means_no_backups():
    term = Script(["", "", "", "AKID1", "secret-xyz", "n"])
    answers = {}
    T.ask_backups(term, answers, FakeDest([("unreachable", "Suslik could not reach the storage.")]))
    assert answers.get("BACKUP") == "skip" and not any(k.startswith("BACKUP_S3") for k in answers)


def test_no_backup_setup_in_this_release_says_where_it_is():
    term = Script([])
    T.ask_backups(term, {}, None)
    assert "Settings ▸ Backups" in term.text


def test_the_skip_and_the_bucket_reach_the_answers_file_but_not_the_choice():
    text = T.answers_text({"BACKUP": "skip", "_BACKUP_KIND": "none", "_BACKUP_TEXT": "off"})
    assert text == "BACKUP=skip\n"


# ============================================================================ optional keys, import cap, updates

def test_every_key_group_can_be_skipped():
    term = Script(["", "", "", ""])
    answers = {}
    T.ask_keys(term, answers)
    assert answers == {} and f"({T.APP_SECRETS})" in term.text


def test_keys_are_asked_hidden_and_pairs_come_together():
    term = Script(["y", "EL-key-1",                  # voice
                   "y", "client-id", "client-secret",   # google
                   "n",                              # flights
                   "y", "1234 " * 16, "777", "hash", ""])   # imports: whatsapp, tg id+hash, no deepseek
    answers = {}
    T.ask_keys(term, answers)
    assert answers == {"ELEVENLABS_API_KEY": "EL-key-1", "GOOGLE_OAUTH_CLIENT_ID": "client-id",
                       "GOOGLE_OAUTH_CLIENT_SECRET": "client-secret", "WHATSAPP_DECRYPTION_KEY": "1234" * 16,
                       "TG_API_ID": "777", "TG_API_HASH": "hash"}
    assert "EL-key-1" not in "\n".join(term.seen) and len(term.hidden_prompts) == 7


def test_a_required_key_of_a_chosen_group_is_asked_again():
    term = Script(["y", "", "x y", "eleven", "n", "n", "n"])
    answers = {}
    T.ask_keys(term, answers)
    assert answers == {"ELEVENLABS_API_KEY": "eleven"}
    assert "Paste it, or answer no above" in term.text and "A key has only letters" in term.text


def test_a_skipped_api_id_skips_its_hash():
    term = Script(["n", "n", "n", "y", "", "", ""])
    answers = {}
    T.ask_keys(term, answers)
    assert answers == {} and not any("api_hash" in p for p in term.prompts)


def test_import_cap_for_a_subscription_is_a_share():
    term = Script(["15", "35"])
    answers = {"AI_PROVIDER": "claude-subscription"}
    T.ask_import_cap(term, answers)
    assert answers["MEMORY_IMPORT_CAP"] == "35%" and "Type 10, 20, 35 or 50." in term.text
    assert T.import_cap_problem("35%", "claude-subscription") is None


def test_import_cap_for_a_key_is_dollars_a_day_or_month():
    term = Script(["", "week", "month"])
    answers = {"AI_PROVIDER": "anthropic-key"}
    T.ask_import_cap(term, answers)
    assert answers["MEMORY_IMPORT_CAP"] == "5/month" and T.import_cap_problem("5/month", "anthropic-key") is None


def test_updates_default_on_for_a_release(tmp_path):
    term = Script([""])
    answers = {}
    T.ask_updates(term, answers, str(tmp_path))
    assert answers["AUTO_UPDATE"] == "on"
    term = Script(["n"])
    T.ask_updates(term, answers, str(tmp_path))
    assert answers["AUTO_UPDATE"] == "off"


def test_updates_off_for_a_git_checkout(tmp_path):
    (tmp_path / ".git").mkdir()
    term = Script([])
    answers = {}
    T.ask_updates(term, answers, str(tmp_path))
    assert answers["AUTO_UPDATE"] == "off" and "git pull" in term.text


# ============================================================================ all of it

def test_the_whole_interview_with_defaults_and_a_redo(monkeypatch, tmp_path):
    monkeypatch.setattr(T, "ROOT", str(tmp_path))
    first = ["", "",                         # subscription, no OpenAI key
             "Alex Example", "Berlin",       # you
             "",                             # automatic address
             "", "", "", "",                 # no optional keys
             "",                             # 20 %
             "",                             # updates on
             "n"]                            # not yet: again
    second = ["2", ANTHROPIC, "", "", "", "", "", "", "", "", "", "", "", "y"]
    term = Script(first + second)
    answers = T.ask_all(term, Deps())
    assert answers["AI_PROVIDER"] == "anthropic-key" and answers["ANTHROPIC_API_KEY"] == ANTHROPIC
    assert answers["OWNER_NAME"] == "Alex Example" and answers["OWNER_TZ"] == "Europe/Berlin"
    assert answers["MEMORY_IMPORT_CAP"] == "5/day" and answers["AUTO_UPDATE"] == "on"
    assert "Your answers:" in term.text and "Going through the questions again" in term.text
    assert ANTHROPIC not in "\n".join(term.seen)
    assert not term.lines


def test_ctrl_d_stops_cleanly():
    def eof(prompt):
        raise EOFError
    term = T.Term(read=eof, secret=eof, write=lambda t: None)
    with pytest.raises(T.Quit):
        T.ask_you(term, {}, "UTC", ZONES)


# ============================================================================ the answers file

def test_the_answers_file_is_private_and_holds_only_answers(tmp_path):
    path = tmp_path / "suslik" / "answers.env"
    T.write_answers(str(path), {"OWNER_NAME": "Alex Example", "ANTHROPIC_API_KEY": ANTHROPIC, "_ADDRESS": "x",
                                "_BACKUP_TEXT": "y", "AI_MONTHLY_LIMIT_USD": ""})
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    text = path.read_text()
    assert text == f"OWNER_NAME=Alex Example\nANTHROPIC_API_KEY={ANTHROPIC}\n"
    assert T.read_answers(str(path)) == {"OWNER_NAME": "Alex Example", "ANTHROPIC_API_KEY": ANTHROPIC}


@pytest.mark.parametrize("key,value", [("OWNER_NAME", 'a"b'), ("OWNER_NAME", "a\nB=c"), ("lower", "x"), ("X", "$y")])
def test_the_answers_file_refuses_what_it_cannot_hold(key, value):
    with pytest.raises(ValueError):
        T.answers_text({key: value})


def test_complete_answers_for_no_input():
    assert T.answers_complete({}) == ["OWNER_NAME", "OWNER_TZ", "AI_PROVIDER"]
    assert T.answers_complete({"OWNER_NAME": "A", "OWNER_TZ": "UTC", "AI_PROVIDER": "anthropic-key"}) == ["ANTHROPIC_API_KEY"]
    assert T.answers_complete({"OWNER_NAME": "A", "OWNER_TZ": "UTC", "AI_PROVIDER": "claude-subscription"}) == []


def test_the_answers_pass_the_installer_and_setup_boot(tmp_path):
    """What the terminal writes is what the cloud-init answers are: setup_boot's merge and the installer's split."""
    spec2 = importlib.util.spec_from_file_location("setup_boot_t2", os.path.join(ROOT, "scripts", "setup_boot.py"))
    boot = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(boot)
    answers = {"OWNER_NAME": "Alex Example", "OWNER_TZ": "Europe/Berlin", "AI_PROVIDER": "anthropic-key",
               "ANTHROPIC_API_KEY": ANTHROPIC, "MEMORY_IMPORT_CAP": "5/day", "SUSLIK_NAME_PREFIX": "abcdef",
               "ELEVENLABS_API_KEY": "eleven", "AUTO_UPDATE": "on"}
    merged = boot.merge_answers(T.status_mod.parse_env(T.answers_text(answers)), "abcdef-93-184-216-34.sslip.io", "https://p")
    options, settings, secrets = T.installer.split_answers(merged)
    assert secrets == {"ANTHROPIC_API_KEY": ANTHROPIC, "ELEVENLABS_API_KEY": "eleven"}
    assert settings["AUTO_UPDATE"] == "on" and settings["SUSLIK_PUBLIC_NAME"] == "abcdef-93-184-216-34.sslip.io"
    assert "SUSLIK_NAME_PREFIX" not in settings


# ============================================================================ starting setup

def test_start_boot_keeps_the_code_out_of_argv(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "progress").write_text("1 install failed\n")
    (state / "fail.message").write_text("old")
    runs = []
    T.start_boot(str(state), "A" * 52, lambda argv: runs.append(argv) or (0, ""), "https://page.example")
    run = runs[-1]
    assert run[:4] == ["systemd-run", "--unit=suslik-setup", "--collect", "--quiet"]
    assert "--setenv=SETUP_PAGE_ORIGIN=https://page.example" in run
    assert not any("A" * 52 in a for a in run)
    codefile = run[run.index("--code-file") + 1]
    assert open(codefile).read().strip() == "A" * 52 and stat.S_IMODE(os.stat(codefile).st_mode) == 0o600
    assert not (state / "progress").exists() and not (state / "fail.message").exists()
    import hashlib
    assert (state / "code.sha256").read_text().strip() == hashlib.sha256(b"A" * 52).hexdigest()
    assert runs[0] == ["systemctl", "stop", "suslik-setup"]


def test_start_boot_failure_is_said(tmp_path):
    with pytest.raises(T.Quit, match="systemd-run"):
        T.start_boot(str(tmp_path), "A" * 52, lambda argv: (1, "Failed to start transient service unit") if
                     argv[0] == "systemd-run" else (0, ""))


# ============================================================================ following setup

def _progress(state, *lines):
    with open(os.path.join(state, "progress"), "a") as f:
        for line in lines:
            f.write(line + "\n")


def _result(state, now):
    return {"server_url": "https://abcdef-93-184-216-34.sslip.io", "pair_code": "PAIRCODE2345", "pair_expires": now + 900,
            "owner": {"username": "owner", "password": "pw-Secret-123",
                      "totp_uri": "otpauth://totp/Suslik:owner?secret=JBSWY3DPEHPK3PXP&issuer=Suslik"},
            "graph": "on", "features_off": ["SERPAPI_KEY"]}


def test_follow_shows_each_step_once_and_returns_the_result(tmp_path):
    state = str(tmp_path)
    setup = T.status_mod.SetupDir(state)
    deps = Deps()
    script = [lambda: _progress(state, "1000000 certificate running"),
              lambda: _progress(state, "1000013 certificate done", "1000013 install running"),
              lambda: None,
              lambda: (_progress(state, "1000300 install done", "1000300 database running", "1000310 database done",
                                 "1000310 assistant running", "1000320 assistant done", "1000320 suslik running",
                                 "1000400 suslik done"), setup.finish(_result(state, 1000400)))]
    deps.on_sleep = lambda: script.pop(0)() if script else None
    term = Script([])
    result = T.Follower(term, setup, deps, {}).run()
    assert result["pair_code"] == "PAIRCODE2345"
    lines = [line for line in term.seen if line.startswith("  ✓") or line.startswith("  …")]
    assert lines[0] == "  …  Getting an HTTPS certificate" and "  ✓  Getting an HTTPS certificate (13 s)" in lines
    assert "  …  Installing Suslik (downloads a few GB: up to 10 minutes)" in lines
    assert "  ✓  Installing Suslik (4 min 47 s)" in lines
    assert len(lines) == len(set(lines))


def test_follow_answers_the_claude_sign_in(tmp_path):
    state = str(tmp_path)
    setup = T.status_mod.SetupDir(state)
    setup.set_action({"kind": "sign-in", "provider": "claude-subscription", "url": "https://claude.com/x?state=s",
                      "needs_code": True})
    deps = Deps()
    sent = []

    def after():
        code = setup.take_signin_code()
        if code:
            sent.append(code)
            if len(sent) == 2:
                setup.set_action(None)
                setup.finish(_result(state, int(deps.now)))
    deps.on_sleep = after
    deps.now_step = 0
    term = Script(["abc", "wrong#state", "right#state"])
    orig_sleep = deps.sleep

    def sleep(s):                       # the wrong code: 25 s pass before it is asked again
        orig_sleep(25 if len(sent) == 1 else s)
    deps.sleep = sleep
    T.Follower(term, setup, deps, {}).run()
    assert sent == ["wrong#state", "right#state"]
    assert "https://claude.com/x?state=s" in term.seen and "That code did not work" in term.text
    assert "Paste the whole code; it has a # in it." in term.text
    assert "right#state" not in "\n".join(term.seen)


def test_follow_refused_key_asks_again_and_sends_new_answers(tmp_path):
    state = str(tmp_path)
    setup = T.status_mod.SetupDir(state)
    setup.fail("install", "the Anthropic API key was refused (HTTP 401): check it and enter it again", "", True)
    deps = Deps()
    answers = {"OWNER_NAME": "Alex Example", "OWNER_TZ": "Europe/Berlin", "AI_PROVIDER": "anthropic-key",
               "ANTHROPIC_API_KEY": ANTHROPIC, "MEMORY_IMPORT_CAP": "5/day", "ELEVENLABS_API_KEY": "eleven"}
    phase = {"n": 0}

    def driver():
        phase["n"] += 1
        if setup.take_retry():                                   # the driver retries and asks for answers
            _progress(state, f"{int(deps.now)} install running")
            setup.set_action({"kind": "answers"})
        got = setup.take_answers()
        if got is not None:
            phase["got"] = got
            setup.set_action(None)
            setup.finish(_result(state, int(deps.now)))
    deps.on_sleep = driver
    term = Script(["", ANTHROPIC2, ""])                           # same choice, a new key, no limit
    T.Follower(term, setup, deps, answers).run()
    assert phase["got"] == {"OWNER_NAME": "Alex Example", "OWNER_TZ": "Europe/Berlin", "AI_PROVIDER": "anthropic-key",
                            "ANTHROPIC_API_KEY": ANTHROPIC2, "MEMORY_IMPORT_CAP": "5/day"}
    assert "Setup needs a different key or AI." in term.text


def test_follow_refused_key_switching_to_the_subscription_asks_the_cap_again(tmp_path):
    state = str(tmp_path)
    setup = T.status_mod.SetupDir(state)
    setup.set_action({"kind": "answers"})
    deps = Deps()
    answers = {"OWNER_NAME": "A", "OWNER_TZ": "UTC", "AI_PROVIDER": "anthropic-key", "ANTHROPIC_API_KEY": ANTHROPIC,
               "MEMORY_IMPORT_CAP": "5/day"}
    got = {}

    def driver():
        g = setup.take_answers()
        if g is not None:
            got.update(g)
            setup.set_action(None)
            setup.finish(_result(state, int(deps.now)))
    deps.on_sleep = driver
    term = Script(["1", "", ""])
    T.Follower(term, setup, deps, answers).run()
    assert got["AI_PROVIDER"] == "claude-subscription" and got["MEMORY_IMPORT_CAP"] == "20%"
    assert "ANTHROPIC_API_KEY" not in got


def test_follow_failure_retry_or_stop(tmp_path):
    state = str(tmp_path)
    setup = T.status_mod.SetupDir(state)
    setup.fail("certificate", "the HTTPS certificate did not come up within 10 minutes", "line1\nline2")
    deps = Deps()

    def driver():
        if setup.take_retry():
            _progress(state, f"{int(deps.now)} certificate running")
            setup.fail("certificate", "the HTTPS certificate did not come up within 10 minutes", "again")
    deps.on_sleep = driver
    term = Script(["", "n"])
    with pytest.raises(T.Quit, match="run the same command again"):
        T.Follower(term, setup, deps, {}).run()
    assert term.text.count("Setup stopped at: Getting an HTTPS certificate") == 2
    assert "ports 80 and 443" in term.text and "    line2" in term.seen


def test_follow_without_a_terminal_stops_at_a_failure_or_a_sign_in(tmp_path):
    setup = T.status_mod.SetupDir(str(tmp_path))
    setup.fail("install", "bad", "")
    with pytest.raises(T.Quit, match="setup failed"):
        T.Follower(Script([]), setup, Deps(), {}, interactive=False).run()
    setup2 = T.status_mod.SetupDir(str(tmp_path / "b"))
    os.makedirs(setup2.path)
    setup2.set_action({"kind": "sign-in", "provider": "claude-subscription", "url": "u"})
    with pytest.raises(T.Quit, match="needs a sign-in"):
        T.Follower(Script([]), setup2, Deps(), {}, interactive=False).run()


# ============================================================================ the end

def test_done_screen_has_the_qr_the_links_and_the_sign_in(tmp_path):
    term = Script([])
    result = _result(str(tmp_path), 1000000)
    T.done_screen(term, result, 1000000, backup_key="abcd1234 efgh5678 ijkl9012 mnop3456")
    text = "\n".join(term.seen)
    assert "open: https://abcdef-93-184-216-34.sslip.io/pair?code=PAIRCODE2345" in text
    assert "suslik://pair?server=https%3A%2F%2Fabcdef-93-184-216-34.sslip.io&code=PAIRCODE2345" in text
    for url in (T.ANDROID_URL, T.MAC_URL, T.IPHONE_URL):
        assert url in text
    assert text.count("pw-Secret-123") == 1 and "Setup key: JBSWY3DPEHPK3PXP" in text
    assert "15 minutes" in text and "Flight search" in text and "abcd1234 efgh5678" in text
    assert "▀" in text or "▄" in text


def test_done_screen_shows_the_drivers_backup_key_from_the_result(tmp_path):
    term = Script([])
    result = {**_result(str(tmp_path), 1000000), "backup_key": "zyxw9876 vuts5432 rq"}
    T.done_screen(term, result, 1000000)
    assert "  zyxw9876 vuts5432 rq" in term.seen


def test_a_new_run_starts_without_the_last_runs_sign_in(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    for name in T.status_mod.RUN_FILES:
        (state / name).write_text("x")
    calls = []
    T.start_boot(str(state), "A" * 52, lambda argv: calls.append(argv) or (0, ""))
    assert not [n for n in T.status_mod.RUN_FILES if (state / n).exists()]
    assert {"signin.early.used", "signin.done", "signin-early"} <= set(T.status_mod.RUN_FILES)


def test_done_screen_qr_is_the_landing_link(tmp_path):
    if not shutil.which("zbarimg"):
        pytest.skip("zbarimg is not installed")
    term = Script([])
    T.done_screen(term, _result(str(tmp_path), 0), 0)
    block = next(s for s in term.seen if "█" in s)
    rows = []
    for line in block.split("\n"):
        cells = line[2:]
        rows += [[c in " ▄" for c in cells], [c in " ▀" for c in cells]]
    w, h, scale = len(rows[0]), len(rows), 4
    pix = b"".join(bytes(b"".join((b"\x00" if d else b"\xff") * scale for d in row)) * scale for row in rows)
    img = tmp_path / "done.pgm"
    img.write_bytes(b"P5 %d %d 255\n" % (w * scale, h * scale) + pix)
    out = subprocess.run(["zbarimg", "--raw", "-q", str(img)], capture_output=True, text=True).stdout.strip()
    assert out == "https://abcdef-93-184-216-34.sslip.io/pair?code=PAIRCODE2345"


def test_done_screen_after_the_code_expired(tmp_path):
    term = Script([])
    T.done_screen(term, _result(str(tmp_path), 0), 5000)
    assert "The pairing code has expired" in "\n".join(term.seen) and not any("█" in s and "pair" in s for s in term.seen)


def test_done_screen_graph_off(tmp_path):
    term = Script([])
    r = _result(str(tmp_path), 0)
    r["graph"] = "off-small-machine"
    T.done_screen(term, r, 0)
    assert T.GRAPH_SMALL_TEXT in term.seen


def test_confirm_saved_insists_and_checks_backup_key_groups(monkeypatch):
    monkeypatch.setattr(T._secrets, "SystemRandom", lambda: type("R", (), {"sample": lambda self, r, k: [0, 2, 3]})())
    term = Script(["", "n", "y", "aaaa1111", "wrong", "cccc3333", "dddd4444"])
    recorded = []
    T.confirm_saved(term, "aaaa1111 bbbb2222 cccc3333 dddd4444", recorded.append)
    assert "Save them first" in term.text and "That is not it" in term.text and "The backup key is saved." in term.text
    assert json.loads(recorded[0]) == {"1": "aaaa1111", "3": "cccc3333", "4": "dddd4444"}


def test_the_confirmation_is_the_backup_pages(tmp_path):
    """What the terminal records is what scripts/backup_key.py takes from the apps: a confirmed key."""
    bk = importlib.util.module_from_spec(importlib.util.spec_from_file_location("bk_t", os.path.join(ROOT, "scripts", "backup_key.py")))
    bk.__spec__.loader.exec_module(bk)
    data = tmp_path / "data"
    (data / "backups" / "config").mkdir(parents=True)
    pw = data / "backups" / "config" / "restic-password"
    pw.write_text("abcdefgh12345678ABCDEFGH87654321zz\n")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "instance.env").write_text(f"STACK_LAYOUT=hardened\nDATA_DIR={data}\n")
    key, record = T.real_backup_key(str(tmp_path))
    assert key == "abcdefgh 12345678 ABCDEFGH 87654321 zz"
    term = Script(["y"] + key.split())
    import random
    T._secrets.SystemRandom = lambda: random.Random(1)
    groups = key.split()
    picks = sorted(random.Random(1).sample(range(len(groups)), 3))
    term = Script(["y"] + [groups[i] for i in picks])
    T.confirm_saved(term, key, record)
    assert bk.confirmed_at(str(pw)) is not None


def test_no_backup_key_without_a_password_file(tmp_path):
    assert T.real_backup_key(str(tmp_path)) == ("", None)


def test_done_screen_says_how_the_first_backup_went(tmp_path):
    r = _result(str(tmp_path), 0)
    r["backup"] = {"state": "on", "where": "Hetzner Object Storage, bucket b", "first": "ok", "message": None}
    term = Script([])
    T.done_screen(term, r, 0, "aaaa1111 bbbb2222")
    assert "Backups: on, every night, to Hetzner Object Storage, bucket b." in "\n".join(term.seen)
    assert "  aaaa1111 bbbb2222" in term.seen
    r["backup"] = {"state": "off", "where": None, "first": None, "message": "No place for backups was given."}
    term = Script([])
    T.done_screen(term, r, 0)
    assert "Backups: off. Set them up any time in the Suslik app: Settings ▸ Backups." in term.seen
    r["backup"] = {"state": "on", "where": "x", "first": "failed", "message": "The first backup failed: no space."}
    term = Script([])
    T.done_screen(term, r, 0)
    assert "Backups: The first backup failed: no space." in term.seen


def test_health_lists_the_failed_checks():
    term = Script([])
    assert T.health(term, lambda argv: (0, "[ok] a\n[ok] b\n")) is True
    term = Script([])
    assert T.health(term, lambda argv: (1, "[ok] a\n[FAIL] graphiti-mcp: restarting\n")) is False
    assert "  [FAIL] graphiti-mcp: restarting" in term.seen


# ============================================================================ commands

def test_go_without_complete_answers_says_what_is_missing(tmp_path):
    path = tmp_path / "answers.env"
    path.write_text("OWNER_NAME=Alex\n")
    term = Script([])
    rc = T.main(["go", "--answers", str(path), "--state", str(tmp_path / "s"), "--no-input"], term, Deps())
    assert rc == 1 and "lacks OWNER_TZ, AI_PROVIDER" in term.flat


def test_done_after_consumption_says_so(tmp_path):
    term = Script([])
    assert T.main(["done", "--state", str(tmp_path)], term, Deps()) == 0
    assert "already set up" in term.text
    T.status_mod.SetupDir(str(tmp_path)).finish(_result(str(tmp_path), 1000000))
    term = Script([])
    T.main(["done", "--state", str(tmp_path)], term, Deps())
    assert "Your Suslik is ready" in term.text


def test_preflight_needs_root(monkeypatch):
    monkeypatch.setattr(T.os, "geteuid", lambda: 1000)
    with pytest.raises(T.Quit, match="sudo"):
        T.preflight(Script([]), Deps())


def test_preflight_refuses_busy_ports(monkeypatch):
    monkeypatch.setattr(T.os, "geteuid", lambda: 0)
    monkeypatch.setattr(T, "ports_in_use", lambda run=None: ["80: nginx"])
    with pytest.raises(T.Quit, match="80: nginx"):
        T.preflight(Script([]), Deps())


def test_docker_is_offered_when_missing():
    class D(Deps):
        def __init__(self):
            super().__init__()
            self.installed = False

        def _run(self, argv):
            self.runs.append(argv)
            if argv[0] == "sh":
                self.installed = True
                return 0, "ok"
            if not self.installed:
                return 1, ""
            return 0, "27.3.1" if argv[1] == "version" else "v2.29.1"
    deps = D()
    T.ensure_docker(Script(["y"]), deps)
    assert any(a[0] == "sh" and "get.docker.com" in a[2] for a in deps.runs)
    with pytest.raises(T.Quit, match="Install Docker"):
        T.ensure_docker(Script(["n"]), D())


def test_the_installer_starts_the_guided_setup_only_on_a_fresh_checkout_in_a_terminal():
    g = T.installer.guided
    assert g([], True, True)
    assert not g([], False, True) and not g([], True, False)
    assert not g(["--answers", "f"], True, True) and not g(["--manual"], True, True) and not g(["--no-start"], True, True)


def test_the_module_runs_as_a_script_and_prints_its_usage():
    out = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "setup_terminal.py"), "nonsense"],
                         capture_output=True, text=True)
    assert out.returncode == 2 and "setup_terminal.py ask" in out.stdout


def test_result_json_is_what_the_page_reads(tmp_path):
    setup = T.status_mod.SetupDir(str(tmp_path))
    setup.finish(_result(str(tmp_path), 7))
    assert json.loads((tmp_path / "result.json").read_text())["pair_code"] == "PAIRCODE2345"


def test_a_city_in_two_regions_is_not_guessed():
    zones = {"Europe/Springfield", "America/Springfield", "Asia/Tokyo"}
    assert T.tz_resolve("springfield", zones) is None and T.tz_resolve("tokyo", zones) == "Asia/Tokyo"


def test_half_a_key_pair_from_an_earlier_answer_is_dropped():
    term = Script(["n", "n", "n", "y", "", "", ""])             # imports: no WhatsApp key, no api_id, no DeepSeek
    answers = {"TG_API_HASH": "old-hash"}
    T.ask_keys(term, answers)
    assert "TG_API_HASH" not in answers


def test_a_failure_the_driver_has_taken_the_retry_for_is_not_asked_about_again(tmp_path):
    """Between the driver taking the retry and marking the step running again, the same failure is still there."""
    state = str(tmp_path)
    setup = T.status_mod.SetupDir(state)
    setup.fail("install", "the build failed", "")
    deps = Deps()
    polls = {"n": 0}

    def driver():
        if setup.take_retry():
            polls["n"] = 1
        elif polls["n"]:
            polls["n"] += 1
            if polls["n"] == 4:
                _progress(state, f"{int(deps.now)} install running", f"{int(deps.now)} install done")
                setup.finish(_result(state, int(deps.now)))
    deps.on_sleep = driver
    term = Script([""])
    T.Follower(term, setup, deps, {}).run()
    assert term.text.count("Setup stopped at") == 1


def test_a_long_step_says_it_is_still_working(tmp_path):
    state = str(tmp_path)
    setup = T.status_mod.SetupDir(state)
    deps = Deps()
    _progress(state, f"{int(deps.now)} install running")

    def driver():
        if deps.now - 1_000_000 >= 400:
            _progress(state, f"{int(deps.now)} install done")
            setup.finish(_result(state, int(deps.now)))
    deps.on_sleep = driver
    term = Script([])
    T.Follower(term, setup, deps, {}).run()
    still = [line for line in term.seen if "still working" in line]
    assert still[:3] == ["     still working (2 min 00 s so far)", "     still working (4 min 00 s so far)",
                         "     still working (6 min 00 s so far)"]


def test_done_is_not_shown_again_once_an_app_has_paired(tmp_path):
    setup = T.status_mod.SetupDir(str(tmp_path))
    setup.finish(_result(str(tmp_path), 1000000))
    os.makedirs(tmp_path / "paired.d")
    (tmp_path / "paired.d" / "paired").write_text("")
    term = Script([])
    T.main(["done", "--state", str(tmp_path)], term, Deps())
    assert "already set up" in term.text and "pw-Secret-123" not in term.text


def test_skipped_backups_are_not_shown_as_a_backup(tmp_path):
    state = str(tmp_path)
    setup = T.status_mod.SetupDir(state)
    deps = Deps()
    _progress(state, "1000000 backups running", "1000000 backups done")
    setup.finish(_result(state, 1000000))
    term = Script([])
    T.Follower(term, setup, deps, {"BACKUP": "skip"}).run()
    assert "  –  No backups (set them up later in the app: Settings ▸ Backups)" in term.seen
    assert not any("first backup" in line for line in term.seen)
    term = Script([])
    T.Follower(term, setup, deps, {"BACKUP_S3_ENDPOINT": "fsn1.your-objectstorage.com"}).run()
    assert "  ✓  Making the first backup and testing that it restores (0 s)" in term.seen


def test_after_a_dropped_connection_the_drivers_backup_note_decides(tmp_path):
    state = str(tmp_path)
    setup = T.status_mod.SetupDir(state)
    setup.note_backup({"state": "on", "where": "x", "first": "ok", "message": None})
    _progress(state, "1000000 backups running", "1000005 backups done")
    setup.finish(_result(state, 1000000))
    term = Script([])
    T.Follower(term, setup, Deps(), {}).run()                     # no answers: the file is gone after the install
    assert "  ✓  Making the first backup and testing that it restores (5 s)" in term.seen


def test_new_answers_are_asked_for_by_the_retry_field_not_by_the_words(tmp_path):
    """The driver's contract (status.py failed.retry): `retry == "answers"` asks for new answers, whatever the message
    says; a message about a key without it is an ordinary failed step (try again or stop)."""
    state = str(tmp_path)
    setup = T.status_mod.SetupDir(state)
    setup.fail("install", "Anthropic did not accept this API key. Copy it again, all of it, and enter it again.", "")
    term = Script(["n"])
    with pytest.raises(T.Quit, match="Setup is waiting"):
        T.Follower(term, setup, Deps(), {"AI_PROVIDER": "anthropic-key"}).run()
    assert "Try this step again?" in term.text and "a different key" not in term.text
    assert "Anthropic did not accept this API key." in term.text                      # shown as the driver says it


# ============================================================================ ssh: keys only, once a key is installed

SSHD_ON = "port 22\npasswordauthentication yes\nkbdinteractiveauthentication no\npermitrootlogin yes\n"
SSHD_OFF = "port 22\npasswordauthentication no\nkbdinteractiveauthentication no\n"


def _homes(tmp_path, keys):
    for user, text in keys.items():
        (tmp_path / user / ".ssh").mkdir(parents=True)
        (tmp_path / user / ".ssh" / "authorized_keys").write_text(text)
    return lambda user: str(tmp_path / user) if (tmp_path / user).exists() else ""


def test_ssh_state_reads_sshd_and_the_keys(tmp_path):
    home_of = _homes(tmp_path, {"root": "", "ubuntu": 'no-pty ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI' + 'E' * 43 + ' e2e\n'})
    st = T.ssh_state(lambda argv: SSHD_ON, ["root", "ubuntu"], home_of)
    assert st == {"passwords": True, "key_users": ["ubuntu"]}
    assert T.ssh_state(lambda argv: SSHD_OFF, ["root"], home_of)["passwords"] is False
    assert T.ssh_state(lambda argv: "", ["root"], home_of)["passwords"] is None            # no sshd at all
    home_of = _homes(tmp_path / "b", {"root": "# a comment, no key\nssh-ed25519 notbase64\n"})
    assert T.ssh_state(lambda argv: SSHD_ON, ["root"], home_of)["key_users"] == []


def test_password_logins_off_only_with_a_key_and_a_yes():
    term = Script([""])
    answers = {}
    T.ask_ssh(term, answers, {"passwords": True, "key_users": ["ubuntu"]})
    assert answers == {"SSH_KEYS_ONLY": "yes"} and "(ubuntu)" in term.text
    term = Script(["n"])
    T.ask_ssh(term, answers, {"passwords": True, "key_users": ["ubuntu"]})
    assert answers == {}
    term = Script([])                                                     # no key: never asked, never turned off
    T.ask_ssh(term, answers, {"passwords": True, "key_users": []})
    assert answers == {} and "Once you log in with an ssh key" in term.flat
    term = Script([])
    T.ask_ssh(term, answers, {"passwords": False, "key_users": ["root"]})
    assert answers == {} and term.seen == []


def test_the_interview_asks_about_ssh_only_where_setup_sh_can_do_it(monkeypatch, tmp_path):
    monkeypatch.setattr(T, "ROOT", str(tmp_path))
    lines = ["", "", "Alex Example", "Berlin", "", "", "", "", "", "", "", "y"]
    deps = Deps()
    deps.ssh = lambda: {"passwords": True, "key_users": ["root"]}
    term = Script(lines[:5] + [""] + lines[5:])
    answers = T.ask_all(term, deps)
    assert answers["SSH_KEYS_ONLY"] == "yes" and "  ssh:                keys only (password logins off)" in term.seen
    deps.ssh = None
    term = Script(lines)
    assert "SSH_KEYS_ONLY" not in T.ask_all(term, deps)


# ============================================================================ 80 columns and plain words

def _too_wide(lines):
    """Lines over 80 columns that could have been wrapped (a line of one unbreakable word, a link, may be longer)."""
    return [line for line in lines if len(line) > 80 and len(line.split()) > 1 and
            not (len(line.split()) == 2 and line.split()[1].startswith(("https://", "suslik://")))]


def test_every_question_and_the_done_screen_fit_80_columns(monkeypatch, tmp_path):
    monkeypatch.setattr(T, "ROOT", str(tmp_path))
    deps = Deps()
    deps.net = FakeNet(local="10.0.2.15", public=GLOBAL_IP)
    deps.backup = FakeDest([])
    term = Script(["3", OPENAI, "", "", "Alex Example", "Berlin", "", "", "", "4",
                   "y", "key-1", "n", "n", "y", "", "", "", "", "", "", "y"])
    T.ask_all(term, deps)
    T.done_screen(term, _result(str(tmp_path), 1000000), 1000000)
    shown = "\n".join(term.seen).split("\n") + [p.rstrip() for p in term.prompts]
    assert _too_wide(shown) == []
    assert "  1) My Claude subscription (Pro or Max)  (recommended)" in shown     # a title, its hint below
    assert "\n     Best if you already pay for Claude." in "\n".join(term.seen)


def test_wrap_keeps_the_indent_and_never_breaks_a_link():
    line = "  1) " + "word " * 30
    out = T.wrap(line).split("\n")
    assert all(len(x) <= 80 for x in out) and all(x.startswith("     ") for x in out[1:])
    link = "https://example.com/" + "a" * 90
    assert "  " + link in T.wrap("  Open: " + link).split("\n")
    assert T.wrap("short") == "short"


def test_a_long_question_is_said_and_its_last_line_asked():
    term = Script(["y"])
    assert term.yes("  Gmail and Calendar: your mail and calendar, through a Google app of your own. Add it now?", False)
    assert len(term.prompts[0]) <= 81 and term.prompts[0].startswith("  ") and term.seen


def test_a_problem_is_indented_under_its_question():
    term = Script(["12", ""])
    term.ask("    WhatsApp backup key", "", check=lambda v: None if not v else "That is not 64 digits.")
    assert "      That is not 64 digits." in term.seen


def test_backups_keep_the_recommendation_on_hetzner_after_a_retry():
    backup = FakeDest([("unreachable", "Suslik could not find s3.example.invalid.")])
    term = Script(["3", "s3.example.invalid", "b", "AK", "SK", "y", "4"])
    T.ask_backups(term, {}, backup)
    marked = [line for line in term.seen if "(recommended)" in line]
    assert len(marked) == 2 and all("Hetzner Object Storage" in line for line in marked)
    assert term.prompts[-1].startswith("Where should backups go [3]")    # the last answer is the default


def test_the_summary_says_the_import_cap_in_words():
    assert T.import_cap_text("5/month") == "$5 a month" and T.import_cap_text("20%") == "20% of your weekly limit"
    term = Script([])
    T.summary(term, {"AI_PROVIDER": "openai-key", "OWNER_NAME": "A", "OWNER_TZ": "UTC", "MEMORY_IMPORT_CAP": "5/day"})
    assert "  Memory import cap:  $5 a day" in term.seen


def test_chat_imports_are_never_listed_as_off_their_keys_are_optional():
    names = ["ELEVENLABS_API_KEY", "WHATSAPP_DECRYPTION_KEY", "TG_API_ID", "TG_API_HASH", "DEEPSEEK_API_KEY",
             "TRAVELPAYOUTS_TOKEN"]
    assert T.features_off(names) == ["Voice"]
    assert T.features_off(["GOOGLE_OAUTH_CLIENT_SECRET", "SERPAPI_KEY"]) == ["Gmail and Calendar", "Flight search"]


def test_done_screen_says_when_the_key_was_never_checked(tmp_path):
    term = Script([])
    r = _result(str(tmp_path), 0)
    T.done_screen(term, r, 0)
    assert "not checked yet" not in term.flat
    r["key_unchecked"] = "OpenAI"
    T.done_screen(term, r, 0)
    assert "Your OpenAI API key is not checked yet: this server could not reach OpenAI during setup." in term.flat


def test_feature_keys_say_where_to_get_them_once_and_are_typed_hidden():
    term = Script(["y", "key-1", "n", "n", "n"])
    answers = {}
    T.ask_keys(term, answers)
    assert answers == {"ELEVENLABS_API_KEY": "key-1"}
    assert "    Get it at https://elevenlabs.io/app/settings/api-keys" in term.seen
    assert term.hidden_prompts == ["    ElevenLabs API key (typed hidden): "]


def test_a_menu_path_is_never_split_across_lines():
    out = T.wrap("  Without backups, everything lives on this one server: if it is lost, your notes and memory "
                 "are gone. Turn them on any time in the Suslik app: Settings ▸ Backups.")
    assert "Settings ▸ Backups." in out.split("\n")[-1] and all(len(x) <= 80 for x in out.split("\n"))
