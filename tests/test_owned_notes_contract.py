# SPDX-License-Identifier: AGPL-3.0-only
"""The contract every importer that writes notes into the owner's vault must pass (scripts/owned_notes.py).

Rule for a public app: an importer may change or delete only a note it can prove it wrote itself (a content
hash it recorded) and never a note the user edited or made, a link, or a file where it wants a folder.

How to add a service: write a driver below (a class with `name`, `root`, `run(chat, texts)` returning the
note paths it should have written, and `stale(chat)`: a path its cleanup removes when the chat's notes move,
or None) and add it to DRIVERS. The enumeration guard at the bottom fails for any file that writes into the
vault and is in neither DRIVERS' `sources` nor NOT_YET.
"""
import importlib.util
import os
import re
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TS = 1584010800


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


on = _load("scripts/owned_notes.py", "owned_notes_contract")


# ---------------------------------------------------------------------------------------------- drivers
class WhatsApp:
    name = "whatsapp"
    sources = ("scripts/whatsapp-render.py",)

    def __init__(self, tmp, monkeypatch):
        self.wr = _load("scripts/whatsapp-render.py", "whatsapp_render_contract")
        self.root = tmp / "vault" / "WhatsApp"
        monkeypatch.setattr(self.wr, "OUT_MD_DIR", str(self.root))
        monkeypatch.setattr(self.wr, "OUT_JSONL", str(tmp / "data" / "wa.jsonl"))
        self.monkeypatch = monkeypatch

    def run(self, chat, texts, split=False):
        self.monkeypatch.setattr(self.wr, "SPLIT_THRESHOLD", 1 if split else 10000)
        recs = [dict(jid="49170@s.whatsapp.net", chat=chat, chat_type="private", msg_id=str(i), ts=TS + i * 86400 * 400,
                     from_me=False, sender=chat, text=t, media=False, mime="", media_url="", media_ext="", label="")
                for i, t in enumerate(texts)]
        self.wr.write_chat(recs)
        self.wr.notes().save()
        d = self.root / chat
        return sorted(d.glob(f"{chat}*.md")) if split else [d / f"{chat}.md"]

    def stale(self, chat):
        return self.root / chat / f"{chat}.md"          # removed when the chat turns yearly


class Telegram:
    """Staging is rendered as build-vault.py does; the copy into the real notes is the guarded step."""
    name = "telegram"
    sources = ("telegram-backup/bin/daily.sh", "telegram-backup/bin/restore-worker.sh",
               "telegram-backup/bin/import-p2.sh")

    def __init__(self, tmp, monkeypatch):
        self.staging = tmp / "staging" / "Telegram"
        self.root = tmp / "vault" / "Telegram"
        self.ledger = str(tmp / "data" / "owned-notes.json")

    def _note(self, chat, texts):
        head = (f'---\ntags: [telegram]\naliases: ["{chat}"]\nchat_id: 1\n---\n\n# {chat}\n'
                f"\n> Telegram · private · {len(texts)} messages · oldest first\n")
        return "\n".join([head] + [f"**2020-03-12 11:00 · {chat}**\n{t}\n" for t in texts]).encode()

    def run(self, chat, texts, split=False):
        before = on.hashes(str(self.staging), {"media"}) if self.staging.exists() else {}
        d = self.staging / chat
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{chat}.md").write_bytes(self._note(chat, texts))
        on.copy(str(self.staging), str(self.root), self.ledger, before, {"media"})
        return [self.root / chat / f"{chat}.md"]

    def stale(self, chat):
        return None                                       # the copy never deletes


class TelegramExtraAccount(Telegram):
    """An extra Telegram account (TELEGRAM_ACCOUNT=<label>): its own data home, staging and ledger, and its notes
    in Telegram/_<label>/ (daily.sh's NOTES_DEST), beside the default account's chat folders."""
    name = "telegram-extra-account"

    def __init__(self, tmp, monkeypatch):
        super().__init__(tmp, monkeypatch)
        self.staging = tmp / "accounts" / "work" / "vault" / "Telegram"
        self.root = tmp / "vault" / "Telegram" / "_work"
        self.ledger = str(tmp / "accounts" / "work" / "data" / "owned-notes.json")


class Consolidation:
    """The memory consolidation job's summaries (scripts/memory_consolidate.py): one note per subject, rebuilt from its
    state. Here a chat is a person and its texts their statements; the note path is <root>/<chat>/<chat>.md as the
    contract's checks expect (the job's own layout is <dir>/People/<Name>.md, the same writer)."""
    name = "consolidation"
    sources = ("scripts/memory_consolidate.py",)

    def __init__(self, tmp, monkeypatch):
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        self.mc = _load("scripts/memory_consolidate.py", "memory_consolidate_contract")
        self.vault = tmp / "vault"
        self.root = self.vault / "Memory Summaries"
        self.state = tmp / "data" / "memory-consolidate" / "state.json"
        monkeypatch.setattr(self.mc, "note_path", lambda subject, title: f"Memory Summaries/{title}/{title}.md")
        self.st = {"version": 1, "units": {}, "titles": {}}

    def run(self, chat, texts, split=False):
        subject = f"person:{chat}"
        self.st["titles"][subject] = chat
        self.st["units"][f"{subject}/2020"] = {"facts_hash": str(len(texts)), "statements": [
            {"date": "2020", "text": t, "records": [{"path": "Telegram/x.md", "day": "2020-03-12"}], "facts": []}
            for t in texts]}
        self.mc.render_all(self.st, self.vault, "2026-12-05", state=self.state)
        return [self.root / chat / f"{chat}.md"]

    def stale(self, chat):
        return None                                   # it never deletes a note


DRIVERS = [WhatsApp, Telegram, TelegramExtraAccount, Consolidation]


def test_telegram_accounts_never_touch_each_others_notes(tmp_path, monkeypatch):
    main, extra = Telegram(tmp_path, monkeypatch), TelegramExtraAccount(tmp_path, monkeypatch)
    [m] = main.run("Ann", ["one"])
    [x] = extra.run("Ann", ["uno"])
    assert m.parent.parent == x.parent.parent.parent      # Telegram/Ann/ and Telegram/_work/Ann/
    m_bytes, x_bytes = m.read_bytes(), x.read_bytes()
    x.write_bytes(x_bytes + b"\nmy line\n")              # edited in the extra account's folder
    edited = x.read_bytes()
    main.run("Ann", ["one", "two"])                       # the default account's run copies all of its staging
    extra.run("Ann", ["uno", "dos"])
    assert x.read_bytes() == edited and b"two" in m.read_bytes() and m.read_bytes() != m_bytes
    # The default account's staging has a chat folder named like the extra account's folder: still kept.
    (main.staging / "_work").mkdir()
    (main.staging / "_work" / "Ann").mkdir()
    (main.staging / "_work" / "Ann" / "Ann.md").write_bytes(b"other")
    main.run("Bob", ["hi"])
    assert x.read_bytes() == edited


@pytest.fixture(params=DRIVERS, ids=lambda d: d.name)
def svc(request, tmp_path, monkeypatch):
    return request.param(tmp_path, monkeypatch)


# ---------------------------------------------------------------------------------------------- contract
def test_creates_and_updates_its_own_notes(svc):
    [note] = svc.run("Ann", ["one"])
    assert b"one" in note.read_bytes()
    [note] = svc.run("Ann", ["one", "two"])
    assert b"two" in note.read_bytes()


@pytest.mark.parametrize("edit", [lambda b: b + b"\nmy line\n", lambda b: b.replace(b"one", b"uno"),
                                  lambda b: b.replace(b"\n", b"\r\n"), lambda b: b""],
                         ids=["added", "changed", "line endings", "emptied"])
def test_a_note_the_user_edited_is_never_overwritten(svc, edit):
    [note] = svc.run("Ann", ["one"])
    note.write_bytes(edit(note.read_bytes()))
    mine = note.read_bytes()
    svc.run("Ann", ["one", "two"])
    assert note.read_bytes() == mine


def test_a_users_own_file_at_the_note_path_is_kept(svc):
    mine = svc.root / "Ann" / "Ann.md"
    mine.parent.mkdir(parents=True)
    mine.write_bytes(b"my own notes about Ann\n")
    svc.run("Ann", ["one"])
    assert mine.read_bytes() == b"my own notes about Ann\n"


def test_a_link_at_the_note_path_is_not_followed(svc, tmp_path):
    target = tmp_path / "elsewhere.md"
    target.write_bytes(b"private")
    link = svc.root / "Ann" / "Ann.md"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    svc.run("Ann", ["one"])
    assert link.is_symlink() and target.read_bytes() == b"private"


def test_a_linked_chat_folder_is_not_written_through(svc, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    svc.root.mkdir(parents=True)
    (svc.root / "Ann").symlink_to(outside, target_is_directory=True)
    svc.run("Ann", ["one"])
    assert os.listdir(outside) == []


def test_a_file_where_the_chat_folder_goes_is_kept_and_other_chats_go_on(svc):
    svc.root.mkdir(parents=True)
    mine = svc.root / "Ann"
    mine.write_bytes(b"my file named like a chat")
    svc.run("Ann", ["one"])
    [other] = svc.run("Bob", ["hi"])
    assert mine.read_bytes() == b"my file named like a chat" and other.exists()


def test_cleanup_removes_only_its_own_unedited_notes(svc, tmp_path):
    stale = svc.stale("Ann")
    if stale is None:
        pytest.skip(f"{svc.name} never deletes notes")
    svc.run("Ann", ["one"])
    assert stale.exists()
    svc.run("Ann", ["one", "two"], split=True)           # its own unedited note is cleaned up
    assert not stale.exists()
    svc.run("Bob", ["one"])
    bob = svc.stale("Bob")
    bob.write_bytes(bob.read_bytes() + b"\nmy line\n")   # edited: must stay
    mine = bob.read_bytes()
    svc.run("Bob", ["one", "two"], split=True)
    assert bob.read_bytes() == mine


def test_a_note_from_before_the_ledger_is_adopted_only_with_proof(svc, tmp_path):
    [note] = svc.run("Ann", ["one"])
    ledger = [p for p in tmp_path.rglob("owned-notes.json")]
    assert ledger, "the service must record what it wrote"
    for p in ledger:
        p.unlink()                                        # as on a host upgraded from code without the ledger
    if hasattr(svc, "wr"):
        svc.wr._NOTES = None
    [note] = svc.run("Ann", ["one", "two"])               # an earlier render that the new one extends
    assert b"two" in note.read_bytes()
    [n2] = svc.run("Cat", ["one"])
    n2.write_bytes(n2.read_bytes() + b"\nmy line\n")
    mine = n2.read_bytes()
    for p in tmp_path.rglob("owned-notes.json"):
        p.unlink()
    if hasattr(svc, "wr"):
        svc.wr._NOTES = None
    svc.run("Cat", ["one", "two"])
    assert n2.read_bytes() == mine


# ---------------------------------------------------------------------------------------------- module
def test_grew_from():
    old = b"h\n> X \xc2\xb7 private \xc2\xb7 1 messages \xc2\xb7 oldest first\n\n**a**\n"
    new = b"h\n> X \xc2\xb7 private \xc2\xb7 2 messages \xc2\xb7 oldest first\n\n**a**\n\n**b**\n"
    assert on.grew_from(old, new)
    assert not on.grew_from(old + b"mine", new)
    assert not on.grew_from(old.replace(b"h\n", b"g\n"), new)
    assert not on.grew_from(b"no header", new)


def test_cli_refuses_staging_inside_the_notes(tmp_path):
    (tmp_path / "Telegram").mkdir()
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts/owned_notes.py"), "copy",
                        str(tmp_path / "Telegram"), str(tmp_path / "Telegram"), "--ledger", str(tmp_path / "l")],
                       capture_output=True, text=True)
    assert r.returncode == 2 and not (tmp_path / "l").exists()


def test_telegram_image_has_the_same_module():
    with open(os.path.join(ROOT, "scripts/owned_notes.py"), "rb") as a, \
            open(os.path.join(ROOT, "telegram-backup/bin/owned_notes.py"), "rb") as b:
        assert a.read() == b.read(), "copy scripts/owned_notes.py to telegram-backup/bin/ (its image's context)"


# ---------------------------------------------------------------------------------------------- enumeration
# Files that write into the vault but are not under this contract yet. Each needs a driver above before a
# public release; keep the reason current. Do not add a new importer here: give it a driver.
NOT_YET = {
    "gmail-importer/gmail_backup.py": "Gmail notes: its own work, joins when it lands",
    "scripts/import-export.py": "chat exports: replaces only notes marked `source:`; needs a driver",
    "scripts/calendar-export.py": "calendar notes: needs a driver",
    "scripts/maps_days.py": "maps notes: needs a driver",
    "scripts/maps_timeline.py": "maps notes: needs a driver",
    "scripts/maps_tracks.py": "maps notes: needs a driver",
    "telegram-backup/bin/build-vault.py": "writes staging only; daily.sh's guarded copy reaches the notes",
    "openclaw/skills/capture/capture.py": "the assistant writes on the owner's request",
    "openclaw/skills/vault-fs/vault.py": "the assistant writes on the owner's request",
    "openclaw/skills/people-registry/people_notes.py": "people pages: needs a driver",
    "scripts/name-from-conversations.py": "may update people notes: needs a check and a driver",
    "telegram-backup/bin/telegram-bot.py": "owner's control bot; check whether it writes notes",
}
# Files that name the vault but don't import notes into it (infrastructure, backups, staging). Matched by the
# scan's rough patterns; listed so a new file still fails.
NOT_NOTES = {
    "proactive/common.py": "paths and settings for host jobs",
    "scripts/backup.py": "copies the vault off the server",
    "scripts/vault-snapshot.sh": "snapshots the vault elsewhere",
    "scripts/connectors_registry.py": "connector catalog",
    "scripts/connectors_run.py": "runs connectors in a sandbox",
    "scripts/healthcheck.py": "health monitor",
    "scripts/installer.py": "installation",
    "scripts/stack-init.py": "installation folders and secrets",
    "scripts/update-check.py": "update check",
    "scripts/updates/ship-build.sh": "release build",
    "selfadmin/execute.py": "host verbs",
    "suslik/deploy/deploy.sh": "server deploy",
    "scripts/whatsapp-import.sh": "runs whatsapp-render.py, which is under the contract",
    "telegram-backup/bin/build-all.sh": "renders the Telegram staging folder only",
    "telegram-backup/bin/import-p1.sh": "renders the Telegram staging folder only",
    "telegram-backup/bin/vault-dirs.py": "names staging folders",
    "graph-tools/contour_label.py": "reads the vault, mounted read-only; writes only its labels and its own state",
    "graph-tools/contour_seal.py": "reads the vault, mounted read-only; writes only the sealed store and its state",
}
VAULT = re.compile(r"OBSIDIAN_DIR|VAULT_DIR|VAULT_HOST_DIR|BRIDGE_VAULT|vault/Telegram")
WRITES = re.compile(r"""open\([^)]*['"][wax]b?['"]|\.write_(?:text|bytes)\(|os\.(?:replace|rename|remove|unlink)\("""
                    r"""|shutil\.(?:rmtree|move|copy)|\brsync\b|\brm -|write_note\(""")


def _writers():
    files = subprocess.run(["git", "-C", ROOT, "ls-files", "*.py", "*.sh"], capture_output=True, text=True,
                           check=True).stdout.split()
    out = set()
    for rel in files:
        if rel.startswith("tests/") or "/test_" in rel or rel.startswith("scripts/owned_notes") \
                or rel == "telegram-backup/bin/owned_notes.py":
            continue
        try:
            with open(os.path.join(ROOT, rel), encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        if VAULT.search(text) and WRITES.search(text):
            out.add(rel)
    return out


def test_every_vault_writer_is_under_the_contract_or_listed():
    covered = {s for d in DRIVERS for s in d.sources}
    missing = sorted(_writers() - covered - set(NOT_YET) - set(NOT_NOTES))
    assert not missing, ("these write into the vault but have no driver in tests/test_owned_notes_contract.py; "
                         f"write one (only change notes you can prove you wrote): {missing}")


def test_guarded_sources_use_the_guard():
    for d in DRIVERS:
        for s in d.sources:
            with open(os.path.join(ROOT, s), encoding="utf-8") as f:
                text = f.read()
            assert "owned_notes" in text, f"{s} is under the contract but doesn't use owned_notes"
            if s.endswith(".sh"):
                assert not re.search(r"^\s*rsync\b", text, re.M), f"{s} copies notes around the guard"
