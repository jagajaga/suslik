# SPDX-License-Identifier: AGPL-3.0-only
"""Which mutants a gate runs. The pull request gate's "m" shards set SUSLIK_MUTANT_SCOPE to the changed files
(scripts/ci-changes.py, .github/workflows/test.yml); a mutant file that asks `wanted` runs only the mutants a change
can reach there. Unset (the nightly run, the full tier, a run on a machine), every mutant runs."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def scope() -> list[str] | None:
    """The changed files, or None when every mutant runs."""
    return os.environ.get("SUSLIK_MUTANT_SCOPE", "").split() or None


def wanted(mutant_file: str, broken: str, tests=(), kits=()) -> bool:
    """Whether this run takes a mutant of `mutant_file` (its __file__) that breaks `broken`, named by the tests (files
    or node ids) it runs and the helpers (kits) they load. A bare name stands for the file of that name in any folder.
    Taken: no scope, or the change touches the mutant file, the file it breaks, one of its tests or kits, or a helper
    under tests/ (anything there not named test_*)."""
    changed = scope()
    if changed is None:
        return True
    own = Path(mutant_file).resolve().relative_to(ROOT).as_posix()
    names = {broken, *(str(t).split("::")[0] for t in tests), *kits}
    for c in changed:
        if c == own or c.startswith("tests/") and not os.path.basename(c).startswith("test_"):
            return True
        if any(c == n or c.endswith("/" + n) for n in names):
            return True
    return False
