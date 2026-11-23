# SPDX-License-Identifier: AGPL-3.0-only
"""Guard: nothing that belongs to ONE installation may be written into tracked code.

Owner identity, the domain, ids, account labels and host paths live in config/instance.env
(docs/PACKAGING.md). This test fails when one of those values — or any absolute home/volume
path, or a hard-coded compose container name — appears in a tracked file outside the allow-list.

What is forbidden is taken from the settings themselves, so the guard needs no list of the
owner's names: every identifying value in the host's config/instance.env is searched for as a
whole word, case-insensitively. Without that file (a fresh clone, CI) only the generic patterns
are checked — run the guard on the installation itself before publishing.

The tests are covered too: they run against a synthetic persona (tests/fixtures/), whose values —
like the example settings' — are fine to publish and are not forbidden.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "config"))
import instance_settings as S  # noqa: E402

# ── allow-list ───────────────────────────────────────────────────────────────────────────
# Whole areas that are not shipped code. docs/PUBLISH_CHECKLIST.md says what happens to each
# of them when the repo is published.
ALLOWED_PREFIXES = (
    "docs/",                    # design notes and runbooks of this installation
    "voice/skills/", ".claude/skills/",        # the owner's personal voice profile
)
# Single files, each with the reason it may still carry instance values.
ALLOWED_FILES = {
    "HANDOFF.md": "project diary of this installation",
    "PLAN.md": "original plan of this installation",
    "openclaw/openclaw.json": "the first host's live gateway config, rewritten by the gateway "
                              "itself; new installs render theirs (untracked at publish time)",
    "tests/test_no_owner_literals.py": "this guard: its self-test feeds it home paths and container names",
    "openclaw/skills/people-registry/people_names.py":
        "table of given-name families (a lexicon, not identity); it lists the owner's first "
        "name next to dozens of others",
}

# The one owner value published on purpose: the copyright holder's name in the licence files
# (docs/LICENSING.md). Only that name, exactly as NOTICE states it, and only in these files;
# every other setting stays forbidden in them, and the name stays forbidden everywhere else.
COPYRIGHT_FILES = ("NOTICE", "COMMERCIAL.md", "CLA.md", "REUSE.toml")
HOLDER_LINE = re.compile(r"Copyright \(C\) \d{4}(?:-\d{4})? (?P<holder>[^\W\d_][^.,;<>\n]*?)\s*[.,;]")

# The contact address NOTICE publishes (commercial licences, security reports): allowed exactly
# as NOTICE states it, and only in the files that tell people how to reach the copyright holder.
CONTACT_FILES = ("NOTICE", "COMMERCIAL.md", "SECURITY.md", "docs/SECURITY.md")
CONTACT_LINE = re.compile(r"^Contact: (?P<mail>[^\s@]+@[^\s@]+\.[^\s@()]+)", re.M)

# ── what is forbidden ────────────────────────────────────────────────────────────────────
# Settings whose values identify the owner or the host. Everything else in instance.env
# (ids of the unix user, model names, the product's own project name) is not identifying.
IDENTIFYING_KEYS = re.compile(
    r"^(OWNER_(?!TZ$).*|TELEGRAM_.*|GMAIL_ACCOUNTS|GOOGLE_PRIMARY_ACCOUNT|BOT_NAME|DOMAIN|"
    r"TS_HOSTNAME|EXIT_NODE_HOST|MEETING_SYNC_URL|BACKUP_REMOTE|BACKUP_MIRROR|BACKUP_HOSTNAME|"
    r"PROJECT_ROOT|.*_DIR|.*_ROOT|.*_FILE|MEDIA_S3_ENV|.*_BIN)$")
MIN_TOKEN = 4          # shorter values (a 3-letter nickname) would match ordinary words
# The product's own name, published on purpose: Suslik is the name of the apps and of their
# server (suslik-gateway), and the code names its skills, hooks and settings after it. An
# installation whose bot is called the same identifies nobody by that word.
PRODUCT_NAMES = {"suslik"}
# Identifiers that carry the copyright holder's handle and are published on purpose, exactly as
# written here, in any file: they name things, not the owner, and cannot change.
PUBLISHED_IDS = {
    "me.jagajaga.suslik": "the Suslik apps' application id (Android package, passkey asset links): "
                          "fixed by the signed app, so the gateway must know it",
    "jagajaga/suslik": "this repository on GitHub: the Suslik deploy downloads the speaker "
                             "models from its models-v1 release",
    "jagajaga/suslik": "this repository on GitHub after its rename from suslik: the Suslik apps "
                       "fetch the feature registry (suslik/features.yml) from it",
}
# Rule files (config/rules/<name>.json) whose every value identifies the installation: the
# assistant's own chat folder and graph namespace. The other rule files are lists of ordinary words.
IDENTIFYING_RULES = ("own_chat",)

GENERIC = {
    "absolute home path": re.compile(r"/home/(?!node\b)[A-Za-z_][\w.-]*|/Users/[A-Za-z_][\w.-]*"),
    "absolute volume path": re.compile(r"/mnt/[A-Za-z0-9_.-]+"),
    "hard-coded container name": re.compile(r"\b(?:suslik|suslik)-[a-z][a-z0-9-]*-1\b"),
}


def identifying_tokens(values: dict) -> set:
    out = set()
    for key, value in values.items():
        if not IDENTIFYING_KEYS.match(key):
            continue
        for item in value.split(","):
            for tok in item.split("="):
                tok = tok.strip()
                if len(tok) >= MIN_TOKEN:
                    out.add(tok.lower())
    return out


def rules_tokens(rules_dir: Path, suffix: str = ".json") -> set:
    """Values of the identifying rule files: each string, its last path component, a trailing id."""
    out = set()

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if not key.startswith("_"):
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            whole = node.strip().strip("/")
            number = re.search(r"\d{6,}$", whole)
            for tok in (whole, whole.rsplit("/", 1)[-1], number.group(0) if number else ""):
                if len(tok) >= MIN_TOKEN:
                    out.add(tok.lower())

    for name in IDENTIFYING_RULES:
        path = rules_dir / f"{name}{suffix}"
        if path.is_file():
            walk(json.loads(path.read_text(encoding="utf-8")))
    return out


def token_regex(tokens):
    if not tokens:
        return None         # an empty alternation would match everywhere
    alt = "|".join(sorted(map(re.escape, tokens), key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{alt})(?!\w)", re.I)


def is_allowed(path: str) -> bool:
    return path.startswith(ALLOWED_PREFIXES) or path in ALLOWED_FILES


def scan(text: str, token_re) -> list:
    """[(line number, what, matched text)] for every forbidden occurrence in `text`."""
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        for what, rx in GENERIC.items():
            for m in rx.finditer(line):
                hits.append((n, what, m.group(0)))
        if token_re is not None:
            for m in token_re.finditer(line):
                hits.append((n, "instance value", m.group(0)))
    return hits


def copyright_holder(root: Path = None) -> str:
    """The holder NOTICE names in its first copyright statement ('' without one)."""
    path = (root or ROOT) / "NOTICE"
    m = HOLDER_LINE.search(path.read_text(encoding="utf-8")) if path.is_file() else None
    return m.group("holder").strip() if m else ""


def blank_published_ids(text: str) -> str:
    """`text` with every PUBLISHED_IDS identifier blanked where it stands alone (not as a part of
    a longer word or id), same length, so line numbers hold."""
    for ident in PUBLISHED_IDS:
        text = re.sub(r"(?<![\w.])" + re.escape(ident) + r"(?![\w-])", lambda m: " " * len(m.group(0)), text)
    return text


def published_on_purpose(path: str, text: str, holder: str, contact: str = None) -> str:
    """`text` with the holder's name and the published contact blanked where `path` may carry
    them, unchanged elsewhere."""
    contact = contact_address() if contact is None else contact
    text = blank_published_ids(text)
    if holder and path in COPYRIGHT_FILES:
        text = text.replace(holder, " " * len(holder))
    if contact and path in CONTACT_FILES:
        text = text.replace(contact, " " * len(contact))
    return text


def contact_address(root: Path = None) -> str:
    """The address NOTICE publishes on its `Contact:` line ('' without one)."""
    path = (root or ROOT) / "NOTICE"
    m = CONTACT_LINE.search(path.read_text(encoding="utf-8")) if path.is_file() else None
    return m.group("mail") if m else ''


def tracked_files() -> list:
    r = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("not a git checkout")
    return [p for p in r.stdout.split("\0") if p]


def read_text(path: str):
    if (ROOT / path).is_symlink():
        return os.readlink(ROOT / path)     # a tracked link's target is content too
    try:
        return (ROOT / path).read_text(encoding="utf-8")
    except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
        return None         # binary, deleted in the work tree, or a submodule


LIVE_SETTINGS = ROOT / "config" / "instance.env"
LIVE_RULES = ROOT / "config" / "rules"
# Invented identities: the neutral example and the synthetic persona the tests run against.
PUBLISHABLE_SETTINGS = ("config/instance.example.env", "tests/fixtures/instance.env")


def tokens_of(path: Path) -> set:
    return identifying_tokens(S.parse(path.read_text(encoding="utf-8")))


def all_tokens() -> set:
    """The installation's own identifying values, minus the invented ones that ship with the code."""
    tokens = tokens_of(LIVE_SETTINGS) if LIVE_SETTINGS.is_file() else set()
    tokens |= rules_tokens(LIVE_RULES)
    for rel in PUBLISHABLE_SETTINGS:
        tokens -= tokens_of(ROOT / rel)
    tokens -= rules_tokens(ROOT / "config" / "rules", ".example.json")
    tokens -= rules_tokens(ROOT / "tests" / "fixtures" / "rules")
    return tokens - PRODUCT_NAMES


def test_no_instance_values_in_tracked_code():
    token_re = token_regex(all_tokens())
    holder = copyright_holder()
    problems = []
    for path in tracked_files():
        if is_allowed(path):
            continue
        text = read_text(path)
        if text is None:
            continue
        text = published_on_purpose(path, text, holder)
        for n, what, found in scan(text, token_re):
            problems.append(f"{path}:{n}: {what}: {found}")
    assert not problems, (
        f"{len(problems)} instance-specific value(s) in tracked code — move them to "
        "config/instance.env (docs/PACKAGING.md):\n" + "\n".join(problems[:80]))


def test_allow_list_has_no_stale_entries():
    """A file that no longer needs its exemption must lose it, so the list only shrinks."""
    if not LIVE_SETTINGS.is_file():
        pytest.skip("needs the installation's config/instance.env: it supplies the forbidden values")
    token_re = token_regex(all_tokens())
    tracked = set(tracked_files())
    stale = []
    for path in ALLOWED_FILES:
        text = read_text(path) if path in tracked else None
        if text is None or not scan(text, token_re):
            stale.append(path)
    assert not stale, f"remove from ALLOWED_FILES (clean or gone): {stale}"


# ── the guard itself must be able to fail ────────────────────────────────────────────────
FIXTURE = {"OWNER_NAME": "Jane Roe", "OWNER_NICKNAMES": "janie,jr,Жанна", "OWNER_TZ": "Europe/Oslo",
           "GMAIL_ACCOUNTS": "homebox=jane@roe.example,acme=jr@acme.example", "DOMAIN": "roe.example",
           "TELEGRAM_OWNER_ID": "424242424", "VAULT_HOST_DIR": "/srv/jane/vault", "PUID": "1000",
           "GRAPH_LLM_MODEL": "some-model", "COMPOSE_PROJECT_NAME": "suslik"}


def test_tokens_come_from_identifying_keys_only():
    assert identifying_tokens(FIXTURE) == {
        "jane roe", "janie", "жанна", "homebox", "jane@roe.example", "acme", "jr@acme.example",
        "roe.example", "424242424", "/srv/jane/vault"}      # no "jr" (too short), tz, uid, model


@pytest.mark.parametrize("line", [
    'NAME = "Jane Roe"', "x = 'JANE ROE'", "привет, Жанна!", "mail jr@acme.example now",
    "chat_id=424242424", "open https://roe.example/secure", "cd /srv/jane/vault/Notes",
    "--account acme", "ROOT=/home/alice/bot", "cp x /mnt/volume_1/data", "/Users/alice/x",
    "docker exec suslik-openclaw-gateway-1 sh", "docker exec suslik-openclaw-gateway-1 sh", "docker stop suslik-memgraph-1",
])
def test_scan_flags(line):
    assert scan(line, token_regex(identifying_tokens(FIXTURE)))


@pytest.mark.parametrize("line", [
    "OWNER = settings.get('OWNER_NAME')", "janiegram", "424242424242", "homework", "acmeology",
    "HOME=/home/node", "tz = 'Europe/Oslo'", "uid 1000", '"${COMPOSE_PROJECT_NAME}-memgraph-1"',
    "suslik-update-check", "suslik-gateway", "Жаннатан",
])
def test_scan_passes(line):
    assert not scan(line, token_regex(identifying_tokens(FIXTURE)))


def test_symlink_targets_are_scanned(tmp_path, monkeypatch):
    (tmp_path / "data").symlink_to("/home/alice/sandbox")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    assert scan(read_text("data"), None)


def test_allow_list_is_exact():
    assert is_allowed("docs/BACKUP.md") and is_allowed("voice/skills/x/SKILL.md")
    assert not is_allowed("tests/test_feeder.py") and not is_allowed("voice/tests/test_split.py")
    assert not is_allowed("eval/tests/test_run.py") and not is_allowed("tests/fixtures/instance.env")
    assert is_allowed("openclaw/openclaw.json")
    assert not is_allowed("scripts/backup.py") and not is_allowed("docsx/a.py")
    assert not is_allowed("openclaw/openclaw.json.example")


def test_synthetic_persona_is_not_forbidden(tmp_path, monkeypatch):
    """Fixture and example values are subtracted; everything else in the live settings stays forbidden."""
    live = tmp_path / "instance.env"
    live.write_text('OWNER_NAME="Alex Example"\nOWNER_NICKNAMES="alex,janie"\nDOMAIN=roe.example\n'
                    "TELEGRAM_OWNER_ID=424242424\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "LIVE_SETTINGS", live)
    monkeypatch.setattr(sys.modules[__name__], "LIVE_RULES", tmp_path / "no-rules")
    assert all_tokens() == {"janie", "roe.example", "424242424"}
    monkeypatch.setattr(sys.modules[__name__], "LIVE_SETTINGS", tmp_path / "absent.env")
    assert all_tokens() == set() and token_regex(all_tokens()) is None
    assert not scan("Alex Example <alex@example.com>", token_regex(all_tokens()))


def test_identifying_rule_files_are_forbidden_too(tmp_path, monkeypatch):
    """The assistant's own chat folder and namespace live in a rule file, not in the settings."""
    rules = tmp_path / "rules"
    rules.mkdir()
    (rules / "own_chat.json").write_text(json.dumps({
        "_about": "words in here are not values", "vault_dirs": ["Telegram/Жанна_Бот/"],
        "graph_namespaces": ["tg_4242424242"]}), encoding="utf-8")
    (rules / "gmail_senders.json").write_text('{"system": ["mailer-daemon"]}', encoding="utf-8")
    assert rules_tokens(rules) == {"telegram/жанна_бот", "жанна_бот", "tg_4242424242", "4242424242"}
    monkeypatch.setattr(sys.modules[__name__], "LIVE_SETTINGS", tmp_path / "absent.env")
    monkeypatch.setattr(sys.modules[__name__], "LIVE_RULES", rules)
    rx = token_regex(all_tokens())
    for line in ('SKIP = "Telegram/Жанна_Бот/"', "open Жанна_Бот/chat.md", 'ns = "tg_4242424242"', "id 4242424242"):
        assert scan(line, rx), line
    for line in ("Telegram/Other/", "mailer-daemon", "tg_42424242421", "words in here are not values"):
        assert not scan(line, rx), line
    # what the example and the test fixtures use is publishable
    fixture = rules_tokens(ROOT / "tests" / "fixtures" / "rules")
    assert fixture and not fixture & all_tokens()


# ── the copyright holder ─────────────────────────────────────────────────────────────────
def public_tree() -> list:
    """The tracked files config/publish-exclude.txt lets into the export."""
    rules = [l.strip() for l in (ROOT / "config" / "publish-exclude.txt").read_text(encoding="utf-8").splitlines()
             if l.strip() and not l.startswith("#")]
    hit = lambda path, rule: path == rule or (rule.endswith("/") and path.startswith(rule))  # noqa: E731
    return [p for p in tracked_files()
            if any(hit(p, r[1:]) for r in rules if r[0] == "+") or not any(hit(p, r[1:]) for r in rules if r[0] == "-")]


def holder_mentions(paths, holder: str, read=read_text) -> list:
    """Files outside COPYRIGHT_FILES that name the holder, in full or by one word of the name.
    Without instance settings (CI) this is what keeps the name where it belongs."""
    words = [w for w in re.findall(r"[^\W\d_]+", holder) if len(w) >= MIN_TOKEN]
    full = re.compile(r"(?<!\w)" + r"\s+".join(map(re.escape, holder.split())) + r"(?!\w)", re.I)
    one = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, words)) + r")(?!\w)", re.I) if words else None
    out = []
    for path in paths:
        text = None if path in COPYRIGHT_FILES else read(path)
        if text is None:
            continue
        text = blank_published_ids(text)
        contact = contact_address()
        if contact and path in CONTACT_FILES:      # the published address may carry a word of the handle
            text = text.replace(contact, " " * len(contact))
        if full.search(text) or (one and path not in ALLOWED_FILES and one.search(text)):
            out.append(path)
    return out


def test_the_copyright_holder_is_named_in_the_licence_files_only():
    holder = copyright_holder()
    if not holder:
        pytest.skip("no NOTICE with a copyright statement")
    public = public_tree()
    assert not holder_mentions(public, holder), "the copyright holder's name outside " + ", ".join(COPYRIGHT_FILES)
    missing = [p for p in COPYRIGHT_FILES if p not in public or holder not in (read_text(p) or "")]
    assert not missing, f"remove from COPYRIGHT_FILES or state the holder there: {missing}"


def test_the_name_audit_lets_the_same_name_through_in_the_same_files():
    import importlib.util
    spec = importlib.util.spec_from_file_location("name_audit_holder", ROOT / "scripts" / "name-audit.py")
    na = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(na)
    assert na.COPYRIGHT_FILES == COPYRIGHT_FILES and na.HOLDER_LINE.pattern == HOLDER_LINE.pattern


def test_only_the_holder_name_is_let_through():
    holder = "Jane Roe"
    rx = token_regex(identifying_tokens(FIXTURE) | {"janie"})
    notice = "suslik — Copyright (C) 2026 Jane Roe. Licensed under AGPL; mail janie at roe.example"
    assert HOLDER_LINE.search(notice).group("holder") == holder
    kept = published_on_purpose("NOTICE", notice, holder)
    assert [found for _, _, found in scan(kept, rx)] == ["janie", "roe.example"]       # the rest still fails
    assert len(scan(published_on_purpose("README.md", notice, holder), rx)) == 3         # anywhere else, the name too
    assert scan(published_on_purpose("NOTICE", "JANE ROE", holder), rx)                  # exactly as NOTICE writes it
    files = {"NOTICE": notice, "README.md": "by jane  roe", "x.py": "# Roe wrote this", "y.md": "Jane wrote it",
             "z": "Janeway", ALLOWED_FILES and next(iter(ALLOWED_FILES)): "Jane, a given name"}
    assert holder_mentions(files, holder, files.get) == ["README.md", "y.md"]   # "Roe" is shorter than a token


def test_published_ids_are_let_through_exactly(monkeypatch):
    holder = "Jane Roe (@janeroe)"
    monkeypatch.setattr(sys.modules[__name__], "PUBLISHED_IDS", {"com.janeroe.app": "the app id"})
    files = {"a.kt": "package com.janeroe.app\n", "b.kt": "package com.janeroe.app2\n",
             "c.kt": "val pkg = \"com.janeroe.app\" // janeroe wrote it\n", "d.md": "id: xcom.janeroe.app\n",
             "e.md": "com.janeroe.apps\n"}
    assert holder_mentions(files, holder, files.get) == ["b.kt", "c.kt", "d.md", "e.md"]
    assert blank_published_ids("com.janeroe.app.debug") == " " * 15 + ".debug"


def test_the_contact_address_is_allowed_only_in_the_contact_files():
    notice = "Copyright (C) 2026 Jane Roe.\n\nContact: jane@example.org (commercial)\n"
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        Path(d, "NOTICE").write_text(notice)
        assert contact_address(Path(d)) == "jane@example.org"
    assert "jane@example.org" not in published_on_purpose("SECURITY.md", "mail jane@example.org", "", "jane@example.org")
    assert "jane@example.org" in published_on_purpose("README.md", "mail jane@example.org", "", "jane@example.org")
    assert "jane@example.org" in published_on_purpose("SECURITY.md", "mail jane@example.org", "", "")
    assert "other@example.org" in published_on_purpose("SECURITY.md", "mail other@example.org", "", "jane@example.org")
