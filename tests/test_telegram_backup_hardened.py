# SPDX-License-Identifier: AGPL-3.0-only
"""The daily Telegram backup in the hardened stack's telegram-backup container (2026-11-30): the groups file lands
where its readers look, the contacts sync reads its Google link from the container's own mount, and the Dropbox
mirror is capped inside the job's time."""
import importlib.util
import io
import json
import os
import pathlib
import re
import sys
import tomllib

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN = ROOT / "telegram-backup" / "bin"
SERVICES = yaml.safe_load((ROOT / "stack" / "compose.yml").read_text(encoding="utf-8"))["services"]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_groups_file_is_written_where_meetings_reads_it():
    # in the image bin/ is /opt/mybot/telegram-backup/bin (Dockerfile), so export-groups writes /opt/mybot/data/
    image_bin = "/opt/mybot/telegram-backup/bin"
    out = os.path.join(os.path.dirname(os.path.dirname(image_bin)), "data", "telegram-groups.json")
    src = (BIN / "export-groups.py").read_text(encoding="utf-8")
    assert 'os.path.join(os.path.dirname(os.path.dirname(BIN)), "data", "telegram-groups.json")' in src
    assert out == "/opt/mybot/data/telegram-groups.json"
    assert "./data:/opt/mybot/data" in SERVICES["telegram-backup"]["volumes"]
    # meetings reads the same host folder as /bot-data (TELEGRAM_GROUPS default)
    assert "./data:/bot-data" in SERVICES["meeting-sync"]["volumes"]
    app = (ROOT / "suslik" / "meetings" / "server" / "app" / "main.py").read_text(encoding="utf-8")
    assert '"/bot-data/telegram-groups.json"' in app


@pytest.fixture
def sync(monkeypatch):
    monkeypatch.setenv("MYBOT_CONFIG_DIR", str(ROOT / "config"))
    sys.path.insert(0, str(ROOT / "config"))
    return _load("sync_google_contacts", BIN / "sync-google-contacts.py")


def test_google_env_names_only_the_account_and_old_credentials_are_ignored(sync, tmp_path, capsys):
    # the live server's google.env still names the pre-stack secrets file: no longer read, and no traceback
    (tmp_path / "google.env").write_text("GOOGLE_SECRETS_FILE=/nonexistent/old-checkout/secrets.env\n"
                                         "GOOGLE_ACCOUNT=Home\n")
    assert sync.load_env(str(tmp_path / "google.env")) == {"account": "home"}
    err = capsys.readouterr().err
    assert "GOOGLE_SECRETS_FILE" in err and "no longer used" in err


def test_the_sync_talks_only_to_google_actions(sync, tmp_path, monkeypatch, capsys):
    """List, create and append go to the service's contacts operations; nothing goes to Google itself."""
    calls = []
    existing = [{"resource": "people/c1", "name": "Ann Lee", "phones": ["+1 555 0100 001"]},
                {"resource": "people/c2", "name": "Bob Roe", "phones": ["+1 555 0100 002"]}]

    class Answer:
        def __init__(self, body):
            self.body = json.dumps(body).encode()

        def __enter__(self):
            return io.BytesIO(self.body)

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout):
        calls.append((req.full_url, json.loads(req.data)))
        op = req.full_url.rsplit("/", 1)[1]
        return Answer({"list": existing, "create": {"created": 1}, "add-phone": {"added": True}}[op])

    monkeypatch.setattr(sync.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(sync.time, "sleep", lambda s: None)
    monkeypatch.setenv("GOOGLE_ACTIONS_URL", "http://google-actions:8000")
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "google.env").write_text("GOOGLE_ACCOUNT=home\n")
    monkeypatch.setattr(sync.settings, "get", lambda k, d=None: str(home) if k == "TELEGRAM_BACKUP_DIR" else d)
    tg = tmp_path / "contacts.json"
    tg.write_text(json.dumps([
        {"first": "Ann", "last": "Lee", "phone": "+1 555 0100 001", "username": ""},      # known number: skipped
        {"first": "Bob", "last": "Roe", "phone": "+1 555 0100 009", "username": ""},      # known name: appended
        {"first": "Cy", "last": "", "phone": "+1 555 0100 003", "username": "cy_tg"}]))   # new
    monkeypatch.setattr(sys, "argv", ["sync", str(tg)])
    sync.main()
    assert [u for u, _ in calls] == ["http://google-actions:8000/contacts/list", "http://google-actions:8000/contacts/create",
                                     "http://google-actions:8000/contacts/add-phone"]
    assert calls[1][1] == {"account": "home", "contacts": [
        {"given": "Cy", "family": "", "phone": "+1 555 0100 003", "telegram": "cy_tg"}]}
    assert calls[2][1] == {"account": "home", "resource": "people/c2", "phone": "+1 555 0100 009"}
    assert "created 1 new, appended number to 1 existing" in capsys.readouterr().err


def test_the_backup_container_holds_no_google_credential():
    svc = SERVICES["telegram-backup"]
    assert [e["path"] for e in svc.get("env_file", [])] == ["${STATE_DIR:-./state}/secrets/telegram.env"]
    assert not any("GOOGLE" in k and k != "GOOGLE_ACTIONS_URL" for k in svc["environment"])
    assert not any("secrets" in v or "google" in v.lower() for v in svc["volumes"])
    src = (BIN / "sync-google-contacts.py").read_text(encoding="utf-8")
    assert "googleapis.com" not in src and "refresh_token" not in src
    assert sorted(svc["networks"]) == ["contacts", "egress"]


def test_the_dropbox_mirror_is_capped_inside_the_jobs_timeout():
    daily = (BIN / "daily.sh").read_text(encoding="utf-8")
    mirror = daily[daily.index('"$RCLONE" copy "$MEDIA_DEST" "$DROPBOX"'):]
    mirror = mirror[:mirror.index("\nelse")]
    cap = re.search(r'--max-duration "\$\{TELEGRAM_MIRROR_MAX_DURATION:-(\d+)h\}" --cutoff-mode soft', mirror)
    assert cap, mirror
    job = tomllib.loads((ROOT / "config" / "jobs.toml").read_text(encoding="utf-8"))["jobs"]["telegram-backup"]
    timeout = re.fullmatch(r"(\d+)h", job["timeout"]).group(1)
    # the run before the mirror took under 30 min on 2026-11-28..30; the mirror's cap leaves room for it
    assert int(cap.group(1)) + 1 < int(timeout)


def test_the_dropbox_mirror_never_asks_for_each_files_date():
    """Dates cost one S3 request per file: 3 hours a day for tens of thousands of files that had not changed."""
    daily = (BIN / "daily.sh").read_text(encoding="utf-8")
    mirror = daily[daily.index('"$RCLONE" copy "$MEDIA_DEST" "$DROPBOX"'):]
    assert "--size-only" in mirror[:mirror.index("||")]
