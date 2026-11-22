# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/whatsapp-freshness.py: fail when the backup is > N hours newer than the newest message."""
import importlib.util
import json
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("wa_fresh", os.path.join(_ROOT, "scripts", "whatsapp-freshness.py"))
wf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wf)

BACKUP = "2026-01-01T12:00:00.500000Z"
BACKUP_TS = 1767268800.5


def _seed(tmp_path, newest, backup=BACKUP):
    (tmp_path / ".backup-time.7").write_text(backup + "\n")
    (tmp_path / ".increments.7.json").write_text(json.dumps({"newest": newest}))


def test_drive_time_parsing():
    assert abs(wf.parse_drive_time(BACKUP) - BACKUP_TS) < 1e-3
    assert wf.parse_drive_time("2026-01-01T12:00:00Z") == 1767268800


def test_fresh_within_window(tmp_path):
    _seed(tmp_path, BACKUP_TS - 47 * 3600)
    assert wf.main(["7", str(tmp_path)]) == 0


def test_stale_beyond_48h_fails(tmp_path, capsys):
    _seed(tmp_path, BACKUP_TS - 49 * 3600)
    assert wf.main(["7", str(tmp_path)]) == 1
    assert "NOT being imported" in capsys.readouterr().err


def test_hours_override_and_disable(tmp_path):
    _seed(tmp_path, BACKUP_TS - 100 * 3600)
    assert wf.main(["7", str(tmp_path), "--hours", "120"]) == 0
    assert wf.main(["7", str(tmp_path), "--hours", "0"]) == 0


def test_missing_evidence_fails(tmp_path):
    assert wf.main(["7", str(tmp_path)]) == 1
