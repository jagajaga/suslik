# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/registry-snapshot.py: the registry's folded names for the front desk's person check (docs/CIRCLES.md §6.1),
the owner's apart from everyone else's, merges followed, the registry opened read-only. Invented people only."""
import importlib.util
import json
import os
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("registry_snapshot", os.path.join(ROOT, "scripts", "registry-snapshot.py"))
rs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rs)


def test_snapshot_splits_the_owner_from_others_and_follows_merges(tmp_path):
    db = sqlite3.connect(tmp_path / "people.db")
    db.executescript("""
      CREATE TABLE person (id TEXT PRIMARY KEY, status TEXT, merged_into TEXT, is_owner INTEGER);
      CREATE TABLE alias (person_id TEXT, text TEXT, norm TEXT);
      INSERT INTO person VALUES ('p1','active',NULL,1), ('p2','active',NULL,0), ('p3','merged','p2',0),
                                ('p4','deleted',NULL,0);
      INSERT INTO alias VALUES ('p1','Alex Example','alex example'), ('p2','Mirela','mirela'),
                               ('p3','Mira','mira'), ('p4','Gone Person','gone person');
    """)
    db.commit()
    db.close()
    before = os.stat(tmp_path / "people.db").st_mtime_ns
    snap = rs.snapshot(str(tmp_path / "people.db"), 1)
    assert snap == {"v": 1, "at": 1, "owner": ["alex example"], "others": ["mira", "mirela"], "merged": {"p3": "p2"}}
    path = rs.write(str(tmp_path / "registry"), snap)
    assert json.load(open(path)) == snap and os.stat(tmp_path / "people.db").st_mtime_ns == before
