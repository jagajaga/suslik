# SPDX-License-Identifier: AGPL-3.0-only
"""Services shown before they move are in nothing that is made from the descriptions: with connectors/shown there,
missing, damaged, or holding more services, the catalogue, the generated files, the jobs, the scopes, the backup plan
and G11's snapshot are the same. Everything is in a temporary copy."""
import dataclasses
import json
import os
import pathlib
import shutil
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (ROOT, os.path.join(ROOT, "scripts"), os.path.join(ROOT, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import connectors_registry as r  # noqa: E402
import extension_gen as g  # noqa: E402
import extension_invariant as ei  # noqa: E402
import jobs  # noqa: E402
from test_backup_plan import fixture_settings  # noqa: E402,F401
from test_owner_invariant import code_copy, env_of, install  # noqa: E402,F401

SHOWN = pathlib.Path(ROOT, "connectors", "shown")


def missing(folder):
    shutil.rmtree(folder)


def damaged(folder):
    for p in folder.glob("*/service.json"):
        p.write_text('{"id": ')


def more(folder):
    """Also one that looks like a description, in both files' names."""
    d = {"id": "extra", "version": 1, "title": "Extra", "blurb": "An invented service.",
         "runs": [{"id": "copy", "run": ["./copy.sh"], "schedule": {"every": "1h"}}]}
    (folder / "extra").mkdir()
    for name in ("service.json", "connector.json"):
        (folder / "extra" / name).write_text(json.dumps(d))


CHANGES = [missing, damaged, more]


def made(root, settings) -> dict:
    parts = root / "connectors"
    cat = r.catalogue(r.Roots(catalog=str(parts / "catalog"), platform=str(parts / "platform"),
                              destinations=str(parts / "destinations"), custom_root=None))
    return {"catalogue": (cat.extensions, cat.destinations, cat.refused), "generated": g.generated(cat, str(root)),
            "jobs": {n: dataclasses.asdict(j) for n, j in jobs.load_all(cat=cat).items()},
            "scopes": g.scopes(cat), "health": g.health_catalog(cat), "sources": g.sources(cat),
            "fragments": g.fragments(cat, {d["id"] for d in cat.extensions}),
            "backup": {layout: dataclasses.asdict(g.backup_plan(cat, layout=layout, settings=settings(layout), extra=None))
                       for layout in ("legacy", "hardened")}}


@pytest.mark.parametrize("change", CHANGES)
def test_nothing_made_from_the_descriptions_changes(tmp_path, fixture_settings, change):  # noqa: F811
    shutil.copytree(os.path.join(ROOT, "connectors"), tmp_path / "connectors", ignore=shutil.ignore_patterns("__pycache__"))
    before = made(tmp_path, fixture_settings)
    assert before["catalogue"][2] == [] and before["jobs"]
    change(tmp_path / "connectors" / "shown")
    assert made(tmp_path, fixture_settings) == before


def test_the_check_fails_when_the_folder_is_read_as_descriptions(tmp_path):
    """Mutant: `shown` as one of Roots."""
    shutil.copytree(SHOWN, tmp_path / "shown")
    more(tmp_path / "shown")
    cat = r.catalogue(r.Roots(catalog=str(tmp_path / "shown"), platform=None, destinations=None, custom_root=None))
    assert cat.refused


@pytest.mark.parametrize("change", CHANGES)
def test_the_owner_invariant_sees_no_difference(install, tmp_path, change):  # noqa: F811
    code = code_copy(tmp_path)
    folder = pathlib.Path(code["catalog"]).parent / "shown"
    env = env_of(install, **code)
    none = ei.snapshot(env)
    shutil.copytree(SHOWN, folder)
    before = ei.snapshot(env)
    change(folder)
    after = ei.snapshot(env)
    assert none == before == after
    assert ei.inconclusive(before, after) == [] and ei.compare(before, after) == ei.compare(after, before) == []
