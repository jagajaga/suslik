# SPDX-License-Identifier: AGPL-3.0-only
"""What a connector remembers between runs.

  - `out/days.sqlite`: one compact row per fetched item that has a day, a table per fetch, so the
    weekly and monthly facts and the brief are computed from the whole history, not just the few
    days the last run re-fetched;
  - `state/seen.json`: each episode key with a hash of what was said for it, so an overlapped
    re-fetch says something again only when it changed;
  - `state/cursors.json`: per fetch, the last window end that was fetched completely.

Everything older than RETAIN_DAYS is forgotten: no fetch reaches further back (backfill is at most
730 days, the overlap at most 30), so nothing older can come back to be said twice."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path

from connectors.engine import out

RETAIN_DAYS = 800
MAX_TEXT = 200            # longer strings (sample series, base64) are not kept in days.sqlite


def compact(value):
    """An item without what facts and the brief never read: lists (per-minute series, samples) and
    long strings are dropped, nested objects kept compact."""
    if isinstance(value, dict):
        kept = {}
        for k, v in value.items():
            if isinstance(v, list) or (isinstance(v, str) and len(v) > MAX_TEXT):
                continue
            kept[k] = compact(v)
        return kept
    return value


class Days:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)

    @staticmethod
    def _table(fetch_id: str) -> str:
        # fetch ids match ^[a-z][a-z0-9_]{0,31}$ (the schema), so this is a plain identifier.
        return f'"f_{fetch_id}"'

    def _ensure(self, fetch_id: str) -> str:
        t = self._table(fetch_id)
        self.db.execute(f"CREATE TABLE IF NOT EXISTS {t} (key TEXT PRIMARY KEY, day TEXT NOT NULL, json TEXT NOT NULL)")
        return t

    def put(self, fetch_id: str, rows: list[tuple[str, str, dict]]) -> None:
        t = self._ensure(fetch_id)
        self.db.executemany(f"INSERT OR REPLACE INTO {t} (key, day, json) VALUES (?, ?, ?)",
                            [(k, d, json.dumps(compact(item), ensure_ascii=False)) for k, d, item in rows])

    def rows(self, fetch_id: str) -> list[dict]:
        t = self._ensure(fetch_id)
        return [{"key": k, "day": d, "item": json.loads(j)}
                for k, d, j in self.db.execute(f"SELECT key, day, json FROM {t} ORDER BY day, key")]

    def prune(self, fetch_ids: list[str], cutoff: dt.date) -> None:
        for fid in fetch_ids:
            self.db.execute(f"DELETE FROM {self._ensure(fid)} WHERE day < ?", (cutoff.isoformat(),))

    def commit(self) -> None:
        self.db.commit()

    def close(self) -> None:
        self.db.close()


class Seen:
    """Episode key -> {"h": hash of name, body and when, "d": the episode's date}."""

    def __init__(self, path: Path):
        self.path = path
        self.keys: dict = out.read_json(path, {})

    def changed(self, key: str, digest: str) -> bool:
        entry = self.keys.get(key)
        return not (isinstance(entry, dict) and entry.get("h") == digest)

    def mark(self, key: str, digest: str, day: str) -> None:
        self.keys[key] = {"h": digest, "d": day}

    def prune(self, cutoff: dt.date) -> None:
        floor = cutoff.isoformat()
        self.keys = {k: v for k, v in self.keys.items() if isinstance(v, dict) and str(v.get("d", "")) >= floor}

    def save(self) -> None:
        out.write_json(self.path, self.keys)


def load_cursors(path: Path) -> dict:
    return out.read_json(path, {})


def save_cursors(path: Path, cursors: dict) -> None:
    out.write_json(path, cursors)
