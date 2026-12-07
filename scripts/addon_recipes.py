#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Recipes: reviewed code of the checkout that runs an add-on of the owner's instead of code of its own
(docs/modules/connectors.md "Add-ons", "Recipes"). An add-on that names `addon.recipe` is proposed, shown, approved,
listed, paused and removed like every other add-on; only what it does is the recipe's, through these hooks:

  check(with) -> [reason]           refuse values the recipe cannot take (before a proposal is kept)
  install(id, with, by)             after his signed approval: make what the recipe keeps (its own record)
  view(id) -> {lastRun, nextRun, did, error, setup}   for the add-on's row (None: nothing to add)
  pause(id) / remove(id)            his pause and remove of the add-on

`backup-copy` copies the encrypted backup to a place he signs in to (scripts/backup_copies.py, when this checkout has
it): its sign-in and its signed turn-on stay its own setup step after approval, because they bind an account the
approval cannot know yet."""
from __future__ import annotations

import importlib
import re

_BAD = re.compile(r"[\x00-\x1f\[\]\\]")
COPY_KINDS = ("dropbox", "drive")


class Refused(Exception):
    def __init__(self, sentence: str):
        super().__init__(sentence)
        self.sentence = sentence


def _copies():
    """scripts/backup_copies.py, or None when this checkout does not have backup copies yet."""
    try:
        return importlib.import_module("backup_copies")
    except ImportError:
        return None


def check(recipe: str, values: dict) -> list[str]:
    if recipe != "backup-copy":
        return [f"There is no recipe {recipe}."]
    out = []
    kind = values.get("kind", "")
    if kind not in COPY_KINDS:
        out.append(f"addon.with.kind is one of {', '.join(COPY_KINDS)}.")
    for k, v in values.items():
        if k not in ("kind", "folder"):
            out.append(f"addon.with.{k} is not a value backup-copy takes (kind, folder).")
        elif _BAD.search(v) or v != v.strip() or (k == "folder" and (v.startswith("/") or ".." in v.split("/"))):
            out.append(f"addon.with.{k} has a character or a path part a backup copy's place cannot hold.")
    return out


def install(recipe: str, cid: str, values: dict, by: str) -> None:
    mod = _copies()
    if mod is None or not hasattr(mod, "make_record"):
        raise Refused("Backup copies are not on this server yet: update Suslik first.")
    mod.make_record(cid, values.get("kind", ""), values.get("folder") or None, made_by=by)


def view(recipe: str, cid: str) -> dict | None:
    mod = _copies()
    if mod is None or not hasattr(mod, "addon_view"):
        return None
    try:
        return mod.addon_view(cid)
    except Exception:                                          # noqa: BLE001 - the row still answers
        return None


def pause(recipe: str, cid: str) -> None:
    """His unsigned pause of an add-on. A backup copy is the exception: pausing it lowers protection, so it is the
    signed backup.copy.pause (its setup's own, scripts/copies_page.py), and the unsigned pause is refused."""
    if recipe == "backup-copy":
        raise Refused("Pausing a copy of your backup is confirmed on your device: use Pause on the copy's page.")
    mod = _copies()
    if mod is not None and hasattr(mod, "pause"):
        mod.pause(cid)


def remove(recipe: str, cid: str) -> None:
    mod = _copies()
    if mod is not None and hasattr(mod, "remove_record"):
        mod.remove_record(cid)
