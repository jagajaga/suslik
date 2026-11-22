# SPDX-License-Identifier: AGPL-3.0-only
"""The Telegram backup's Go helpers (telegram-backup/tools): this project's code over
MIT/BSD libraries only, no Telegram application built in, and the same session reader in all of them."""
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "telegram-backup" / "tools"
NAMES = ("getmedia", "getcontacts", "getchatmembers")


def test_all_tools_share_one_session_reader():
    for name in ("session.go", "session_test.go"):
        texts = {(TOOLS / n / name).read_text(encoding="utf-8") for n in NAMES}
        assert len(texts) == 1, name


@pytest.mark.parametrize("tool", NAMES)
def test_no_copyleft_module_and_no_tdl(tool):
    mods = (TOOLS / tool / "go.mod").read_text(encoding="utf-8") + (TOOLS / tool / "go.sum").read_text(encoding="utf-8")
    assert "iyear/" not in mods                     # tdl (AGPL-3.0) is a separate program, never a library here
    for path in (TOOLS / tool).glob("*.go"):
        assert "iyear/" not in path.read_text(encoding="utf-8"), path.name


@pytest.mark.parametrize("tool", NAMES)
def test_no_telegram_application_is_built_in(tool):
    for path in (TOOLS / tool).glob("*.go"):
        text = path.read_text(encoding="utf-8")
        if path.name.endswith("_test.go"):
            continue
        assert not re.search(r"\b[0-9a-f]{32}\b", text), path.name       # an api_hash
        assert not re.search(r"NewClient\(\s*\d", text), path.name        # an api_id


def common(tmp_path, file_text, env):
    """Run _common.sh's loader on a data home whose config/telegram-app.env is `file_text`."""
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "telegram-app.env").write_text(file_text, encoding="utf-8")
    script = (ROOT / "telegram-backup" / "bin" / "_common.sh").read_text(encoding="utf-8")
    loader = script[script.index("tb_load_app() {"):script.index("\n}\n", script.index("tb_load_app() {")) + 3]
    out = subprocess.run(["bash", "-c", loader + f'tb_load_app "{tmp_path}/config/telegram-app.env"; '
                          'printf "%s|%s|%s" "${TG_API_ID:-}" "${TG_API_HASH:-}" "${OTHER:-}"'],
                         capture_output=True, text=True, env={"PATH": os.environ["PATH"], **env}, check=True)
    return out.stdout


def test_the_older_layout_reads_its_application_from_the_data_home(tmp_path):
    good = "TG_API_ID=12345\nTG_API_HASH=0123456789abcdef0123456789abcdef\nOTHER=x\n"
    assert common(tmp_path, good, {}) == "12345|0123456789abcdef0123456789abcdef|"      # only the two keys
    assert common(tmp_path, good, {"TG_API_ID": "7"}) == "7|0123456789abcdef0123456789abcdef|"   # environment wins
    assert common(tmp_path, "TG_API_ID=1;touch /tmp/x\nTG_API_HASH=$(id)\n", {}) == "||"      # values are plain words


def test_an_installation_gets_them_from_its_own_secrets():
    import importlib.util
    spec = importlib.util.spec_from_file_location("stack_init_tg", ROOT / "scripts" / "stack-init.py")
    init = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(init)
    assert init.SCOPES["telegram"] == ["TG_API_ID", "TG_API_HASH"]
    compose = (ROOT / "stack" / "compose.yml").read_text(encoding="utf-8")
    service = compose[compose.index("\n  telegram-backup:\n"):compose.index("\n  whatsapp-importer:\n")]
    assert "secrets/telegram.env" in service
    installer = (ROOT / "scripts" / "installer.py").read_text(encoding="utf-8")
    assert '"secrets": ["TG_API_ID", "TG_API_HASH",' in installer
