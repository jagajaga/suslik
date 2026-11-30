# SPDX-License-Identifier: AGPL-3.0-only
"""The daily Telegram backup in the hardened stack's telegram-backup container (2026-11-30): the groups file lands
where its readers look, the contacts sync reads its Google link from the container's own mount, and the Dropbox
mirror is capped inside the job's time."""
import importlib.util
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


def test_the_google_link_file_is_found_beside_google_env(sync, tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "google-link.env").write_text("GOOGLE_OAUTH_CLIENT_ID=cid\nGOOGLE_OAUTH_CLIENT_SECRET=cs\n"
                                         "GOOGLE_REFRESH_TOKEN_HOME=rt\n")
    (cfg / "google.env").write_text("GOOGLE_SECRETS_FILE=google-link.env\nGOOGLE_ACCOUNT=home\n")
    env = sync.load_env(str(cfg / "google.env"))
    assert (env["GOOGLE_CLIENT_ID"], env["GOOGLE_CLIENT_SECRET"], env["GOOGLE_REFRESH_TOKEN"]) == ("cid", "cs", "rt")


def test_a_google_link_file_the_container_cannot_see_skips_cleanly(sync, tmp_path, capsys):
    # the live server's google.env still named the pre-stack <old checkout>/secrets.env: a traceback every night
    (tmp_path / "google.env").write_text("GOOGLE_SECRETS_FILE=/nonexistent/old-checkout/secrets.env\n")
    with pytest.raises(SystemExit) as e:
        sync.load_env(str(tmp_path / "google.env"))
    assert e.value.code == 0
    err = capsys.readouterr().err
    assert "/nonexistent/old-checkout/secrets.env" in err and str(tmp_path) in err and "Traceback" not in err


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
