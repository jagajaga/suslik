# SPDX-License-Identifier: AGPL-3.0-only
"""The jobs of services shown before they move (connectors/shown) stay exactly as they are today: each golden in
tests/fixtures/extensions/golden/today is the job's entry in config/jobs.toml, with its module, and by-modules.json
is which of them run for each MODULES value. Nothing is started."""
import dataclasses
import json
import os
import pathlib
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (ROOT, os.path.join(ROOT, "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import connectors_registry as r  # noqa: E402
import extension_gen  # noqa: E402
import installer  # noqa: E402
import jobs  # noqa: E402
from selfadmin import execute  # noqa: E402

TODAY = pathlib.Path(__file__).parent / "fixtures/extensions/golden/today"
BY_MODULES = json.loads((TODAY / "by-modules.json").read_text())["jobs_by_modules"]
GOLDEN = {p.stem: json.loads(p.read_text()) for p in sorted(TODAY.glob("*.json")) if p.stem != "by-modules"}
MODULES = sorted({g["module"] for g in GOLDEN.values()})
LISTED = {name for names in BY_MODULES.values() for name in names}


def plain(job) -> dict:
    return json.loads(json.dumps(dataclasses.asdict(job), default=sorted))


def of(module: str, found) -> set[str]:
    return {name for name, job in found.items() if job.module == module}


def running(found, modules: str) -> list[str]:
    return sorted(LISTED & set(jobs.active(found, {m for m in modules.split(",") if m})))


def test_todays_jobs_are_in_the_manifest_unchanged():
    found = jobs.load()
    assert GOLDEN and set(GOLDEN) <= LISTED
    for name, want in GOLDEN.items():
        assert plain(found[name]) == want, name
    for module in MODULES:
        assert of(module, found) == {name for name, g in GOLDEN.items() if g["module"] == module}


def test_no_description_makes_one_of_them():
    assert not set(GOLDEN) & set(extension_gen.jobs(r.catalogue(r.Roots()), strict=True))


@pytest.mark.parametrize("modules", sorted(BY_MODULES))
def test_exactly_todays_jobs_run_for_each_modules_value(modules):
    assert running(jobs.load(), modules) == running(jobs.load_all(), modules) == BY_MODULES[modules]


@pytest.mark.parametrize("change", ["removed", "module", "schedule"])
def test_the_checks_fail_on_a_job_that_changed(change):
    """Mutants: a job left out, under another module, or at another time."""
    name = next(iter(GOLDEN))
    found = jobs.load()
    if change == "removed":
        del found[name]
    else:
        found[name] = dataclasses.replace(found[name], **({"module": "gmail"} if change == "module" else {"cron": ["1 1 * * *"]}))
    assert name not in found or plain(found[name]) != GOLDEN[name]
    if change != "schedule":
        assert any(running(found, m) != BY_MODULES[m] for m in BY_MODULES)


@pytest.mark.parametrize("module", MODULES)
def test_the_installer_and_the_timers_have_todays_jobs(monkeypatch, module):
    monkeypatch.setattr(execute.store, "ROOT", ROOT)
    mine = {name: g for name, g in GOLDEN.items() if g["module"] == module}
    with open(jobs.MANIFEST, encoding="utf-8") as f:
        assert sorted(installer.module_jobs(module, f.read())) == sorted(mine)
    assert execute._timers(module) == sorted(f"{g['systemd']}.timer" for g in mine.values())


@pytest.mark.parametrize("layout", ["hardened", "legacy"])
@pytest.mark.parametrize("modules", sorted(BY_MODULES))
def test_the_assistant_may_start_todays_jobs(monkeypatch, modules, layout):
    monkeypatch.setattr(execute.store, "ROOT", ROOT)
    monkeypatch.setattr(execute, "modules_on", lambda: {m for m in modules.split(",") if m})
    monkeypatch.setattr(execute, "layout", lambda: layout)
    assert sorted(LISTED & set(execute.runnable_jobs())) == BY_MODULES[modules]
