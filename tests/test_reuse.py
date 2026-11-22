# SPDX-License-Identifier: AGPL-3.0-only
# REUSE-IgnoreStart  (this file writes about the SPDX lines it checks; the linter must not read them)
"""Copyright and licence metadata of the public tree (scripts/spdx.py): every source file says
its licence, REUSE.toml covers the rest, every licence named has its text in LICENSES/, and no
file but REUSE.toml carries a copyright line."""
import importlib.util
import os
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("spdx", os.path.join(ROOT, "scripts", "spdx.py"))
spdx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(spdx)


@pytest.fixture(scope="module")
def public():
    if subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True).returncode != 0:
        pytest.skip("not a git checkout")
    return spdx.public_paths(ROOT)


def test_every_source_file_states_its_licence(public):
    assert not spdx.missing(ROOT, public), "scripts/spdx.py add"


def test_reuse_metadata_is_consistent(public):
    assert not spdx.metadata_problems(ROOT, public)


def test_upstream_files_are_not_claimed():
    assert all(spdx.comment_for(p, "") is None for p in spdx.NOT_OURS)


@pytest.mark.parametrize("path,first,prefix", [
    ("a/x.py", "", "#"), ("x.sh", "", "#"), ("stack/gateway/Dockerfile", "", "#"),
    ("graphiti-feeder/Dockerfile.anthropic", "", "#"), ("t/main.go", "", "//"), ("x.mjs", "", "//"),
    ("install", "#!/bin/sh", "#"), ("scripts/dev", "#!/usr/bin/env bash", "#"), ("tool", "#!/usr/bin/env python3", "#"),
    ("README.md", "", None), ("a.json", "", None), ("stack/selfadmin/mask/empty", "", None), ("go.sum", "", None),
])
def test_which_files_are_marked(path, first, prefix):
    assert spdx.comment_for(path, first) == prefix


@pytest.mark.parametrize("before,prefix,after", [
    ("#!/bin/sh\necho hi\n", "#", "#!/bin/sh\n# SPDX-License-Identifier: AGPL-3.0-only\necho hi\n"),
    ('"""Doc."""\nimport os\n', "#", '# SPDX-License-Identifier: AGPL-3.0-only\n"""Doc."""\nimport os\n'),
    ("#!/usr/bin/env python3\n# -*- coding: utf-8 -*-\nx = 1\n", "#",
     "#!/usr/bin/env python3\n# -*- coding: utf-8 -*-\n# SPDX-License-Identifier: AGPL-3.0-only\nx = 1\n"),
    ("# syntax=docker/dockerfile:1\nFROM x\n", "#", "# syntax=docker/dockerfile:1\n# SPDX-License-Identifier: AGPL-3.0-only\nFROM x\n"),
    ("// tool: does a thing.\npackage main\n", "//", "// SPDX-License-Identifier: AGPL-3.0-only\n\n// tool: does a thing.\npackage main\n"),
])
def test_the_line_goes_after_what_must_stay_first(before, prefix, after):
    assert spdx.with_line(before, prefix) == after
    assert spdx.has_line(after) and not spdx.has_line(before)


def test_the_checks_can_fail(tmp_path):
    (tmp_path / "LICENSES").mkdir()
    (tmp_path / "LICENSES" / "AGPL-3.0-only.txt").write_text("text", encoding="utf-8")
    (tmp_path / "REUSE.toml").write_text('version = 1\n[[annotations]]\npath = "**"\nSPDX-License-Identifier = "AGPL-3.0-only"\n',
                                         encoding="utf-8")
    (tmp_path / "ok.py").write_text("# SPDX-License-Identifier: AGPL-3.0-only\nx = 1\n", encoding="utf-8")
    (tmp_path / "bad.py").write_text("x = 1\n" * 20 + "# SPDX-License-Identifier: AGPL-3.0-only\n", encoding="utf-8")
    (tmp_path / "named.sh").write_text("# SPDX-License-Identifier: MIT\n# SPDX-FileCopyrightText: 2026 Jane Roe\n",
                                       encoding="utf-8")
    paths = ["REUSE.toml", "ok.py", "bad.py", "named.sh"]
    assert spdx.missing(str(tmp_path), paths) == ["bad.py", "named.sh"]
    assert spdx.metadata_problems(str(tmp_path), paths) == [
        "named.sh: SPDX-FileCopyrightText in a file (copyright lines belong in REUSE.toml)", "LICENSES/MIT.txt is missing"]
    (tmp_path / "REUSE.toml").write_text("version = 1\n", encoding="utf-8")
    assert 'REUSE.toml: no annotation of path "**" with AGPL-3.0-only' in spdx.metadata_problems(str(tmp_path), ["REUSE.toml"])
# REUSE-IgnoreEnd
