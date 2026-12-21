# SPDX-License-Identifier: AGPL-3.0-only
"""The never-without-asking categories the labeller asks about are the registry's own (frontdesk/circle_parts.json
`never`, those `by: labeller`), by the same ids: desk-export leaves out a fact of any of them, so one the labeller
never asks would be signed. Kept apart from tests/test_contour_label.py, which the mutant harness runs in a copy
without the front desk."""
import json
from pathlib import Path

import contour_label as L

REG = Path(__file__).resolve().parents[1] / "frontdesk" / "circle_parts.json"


def test_the_labeller_asks_every_never_category_the_registry_gives_it():
    reg = json.loads(REG.read_text("utf-8"))
    assert set(L.NEVER_IDS) == {n["id"] for n in reg["never"] if n["by"] == "labeller"}


def test_the_labeller_suggests_only_the_registrys_part_kinds():
    """Each part's suggested kind (contour_label.KIND_IDS) is one of the registry's part kinds, by the same ids: the
    circles Suslik proposes are one per part of such a kind (ticks.proposals)."""
    reg = json.loads(REG.read_text("utf-8"))
    assert set(L.KIND_IDS) == {k["id"] for k in reg["kinds"] if k["per"] == "part"}
