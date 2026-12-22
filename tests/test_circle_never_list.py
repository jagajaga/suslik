# SPDX-License-Identifier: AGPL-3.0-only
"""The never-without-asking categories the labeller asks about are the registry's own (frontdesk/circle_parts.json
`never`, those `by: labeller`), by the same ids: desk-export leaves out a fact of any of them, so one the labeller
never asks would be signed. Kept apart from tests/test_contour_label.py, which the mutant harness runs in a copy
without the front desk."""
import json
from pathlib import Path

import pytest

import contour_label as L

REG = Path(__file__).resolve().parents[1] / "frontdesk" / "circle_parts.json"


def test_the_labeller_asks_every_never_category_the_registry_gives_it():
    reg = json.loads(REG.read_text("utf-8"))
    assert set(L.NEVER_IDS) == {n["id"] for n in reg["never"] if n["by"] == "labeller"}


def test_the_parts_job_and_the_gateway_give_only_the_registrys_part_kinds():
    """Each automatic part's kind (graph-tools/contour_parts.py KIND_IDS, src/contours.js PART_KINDS) is a kind of the
    registry with `per: "part"`, so the app can sign it in contours.set with the part's name."""
    import re
    pytest.importorskip("numpy")   # contour_parts needs it; the Python 3.11 run has none (requirements-dev.in)
    import contour_parts as P
    reg = json.loads(REG.read_text("utf-8"))
    kinds = [k["id"] for k in reg["kinds"] if k["per"] == "part"]
    assert list(P.KIND_IDS) == kinds
    js = (REG.parents[1] / "suslik" / "src" / "contours.js").read_text("utf-8")
    assert re.findall(r"'([a-z_]+)'", re.search(r"export const PART_KINDS = \[(.*?)\];", js).group(1)) == kinds
