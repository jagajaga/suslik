# SPDX-License-Identifier: AGPL-3.0-only
"""Garmin Connect for the connector framework (connectors spec §7, §8): runs inside the sandbox, through the
egress proxy, as `fetch(ctx)`.

Session first. `Garmin()` is built with no email and no password and signs in from the saved session
(state/tokens/, Garmin's own tokens). The password is not on stdin then, and the orchestrator has not opened the
vault. Only when Garmin rejects the session (or there is none) does the run stop with "needs sign-in"; the
orchestrator then opens the sealed login, once, and runs this again with `{"email", "password"}` on stdin. That
second run signs in with the password, and Garmin's emailed code cannot be typed in a background run, so a code
request ends it with "Sign in to Garmin again" (the apps show it).

The skill's store: the fetchers of the skill (garmin_monitor, mounted beside this file) fill out/store.sqlite;
the orchestrator publishes that file as the assistant's garmin.sqlite. The skill's own notes and saved reports live
in that published file, so the orchestrator hands its last copy in as state/host.sqlite and those two tables are
taken from it before fetching (what the owner wrote to them is not lost). The first run starts from that copy,
history included, instead of fetching a year again.

What the engine remembers (episodes, weekly facts) comes from the `daily` rows returned: one per complete day."""
from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

SIGN_IN_AGAIN = "Sign in to Garmin again"
DAYS = 365                  # how far back a first run (no store yet) fills
RECENT = 2                  # days refreshed on every run: yesterday and today
SKILL_TABLES = ("user_notes", "recommendations_log")
DAILY_DAYS = 800            # how many days of rows the engine's episodes and facts are made from


class NeedsCode(Exception):
    """Garmin asked for the emailed code; a background run has nobody to ask."""


def _auth_error(e: Exception) -> bool:
    return e.__class__.__name__ == "GarminConnectAuthenticationError"


def _stop(ctx, e: Exception):
    """End the run for a sign-in problem Garmin's exception names; anything else propagates as it is. The
    sentence comes from the exception's class alone: its text may quote the account."""
    if _auth_error(e):
        ctx.needs_signin(SIGN_IN_AGAIN)
    name = e.__class__.__name__
    if name == "GarminConnectTooManyRequestsError":
        ctx.fail("Garmin asks to wait before signing in again; it will be tried again later")
    if name == "GarminConnectConnectionError":
        ctx.fail("Could not reach Garmin; it will be tried again later")


def _client(ctx, garmin_cls):
    """A signed-in client, from the saved session when it works, else from the password the orchestrator passed."""
    tokens = ctx.state / "tokens"
    secret = ctx.secret()
    if not secret:
        client = garmin_cls()
        try:
            client.login(str(tokens))
        except Exception as e:  # noqa: BLE001
            _stop(ctx, e)
            raise
        return client
    email, password = secret.get("email"), secret.get("password")
    if not isinstance(email, str) or not isinstance(password, str) or not email or not password:
        ctx.needs_signin(SIGN_IN_AGAIN)
    tokens.mkdir(exist_ok=True)
    if getattr(ctx, "sandboxed", False):
        # in the sandbox the trusted side (a re-sign-in in the apps) replaces this directory: it is not ours alone
        os.chmod(tokens, 0o777)
    asked = []

    def no_code() -> str:
        asked.append(True)
        raise NeedsCode()

    client = garmin_cls(email=email, password=password, prompt_mfa=no_code)
    try:
        client.login(str(tokens))
    except Exception as e:  # noqa: BLE001
        # the library wraps whatever prompt_mfa raises in its own connection error: whether Garmin asked for the
        # emailed code is what we saw, not what the exception says
        if asked:
            ctx.needs_signin(SIGN_IN_AGAIN)
        _stop(ctx, e)
        raise
    if asked:
        ctx.needs_signin(SIGN_IN_AGAIN)
    return client


def _open_store(ctx, gm) -> sqlite3.Connection:
    store, host = ctx.out / "store.sqlite", ctx.state / "host.sqlite"
    if not store.exists() and host.is_file():
        shutil.copyfile(host, store)                 # history and notes carry over; nothing is fetched twice
    gm.init_db(str(store))
    con = sqlite3.connect(str(store), timeout=60)
    con.execute("PRAGMA busy_timeout = 60000")
    # every fetcher commits, a year of days is thousands of commits: a killed run (the process, not the machine) loses
    # nothing with this off, and a power cut only costs a fetch again, since the file is published, not the source
    con.execute("PRAGMA synchronous = OFF")
    if host.is_file():
        _take_skill_tables(con, host)
    return con


def _take_skill_tables(con: sqlite3.Connection, host: Path) -> None:
    """The owner's notes and saved reports as the skill last left them: the published file is theirs."""
    try:
        con.execute("ATTACH DATABASE ? AS host", (str(host),))
        for table in SKILL_TABLES:
            if con.execute("SELECT 1 FROM host.sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                cols = ", ".join(r[1] for r in con.execute(f"PRAGMA main.table_info({table})"))
                con.execute(f"DELETE FROM main.{table}")
                con.execute(f"INSERT INTO main.{table} ({cols}) SELECT {cols} FROM host.{table}")
        con.commit()
    except sqlite3.Error:
        con.rollback()                                # a copy caught mid-write: keep what the store has
    finally:
        try:
            con.execute("DETACH DATABASE host")
        except sqlite3.Error:
            pass


def _daily_rows(con: sqlite3.Connection, last: str, first: str) -> list[dict]:
    """One item per complete day in [first, last]: the numbers the episodes and facts say."""
    rows = []
    q = """
        SELECT d.date, d.total_steps, COALESCE(h.resting_hr, d.resting_hr), s.sleep_score, s.total_sleep_min,
               s.deep_sleep_min, s.rem_sleep_min, v.last_night_avg, v.status, d.body_battery_high, d.avg_stress
        FROM daily_summary d
        LEFT JOIN sleep_data s ON s.date = d.date
        LEFT JOIN hrv_data v ON v.date = d.date
        LEFT JOIN heart_rate h ON h.date = d.date
        WHERE d.date >= ? AND d.date <= ? ORDER BY d.date"""
    for (day, steps, rhr, score, sleep, deep, rem, hrv, status, bb, stress) in con.execute(q, (first, last)):
        acts = con.execute("SELECT name, type_key, distance_m, duration_s FROM activities WHERE date = ? "
                           "ORDER BY activity_id", (day,)).fetchall()
        rows.append({
            "day": day, "steps": steps, "resting_hr": rhr, "sleep_score": score,
            "sleep_s": sleep * 60 if sleep is not None else None,
            "deep_s": deep * 60 if deep is not None else None,
            "rem_s": rem * 60 if rem is not None else None,
            "hrv": hrv, "hrv_status": status, "body_battery_high": bb, "avg_stress": stress,
            "workouts": _workouts(acts)})
    return rows


def _workouts(acts) -> str:
    """"Run 5.2 km 31 min; Yoga 45 min", or "none"; short enough for the engine to keep it (200 characters)."""
    parts = []
    for name, kind, distance, duration in acts:
        label = str(name or kind or "Workout")[:30]
        bits = [label]
        if distance and distance >= 100:
            bits.append(f"{distance / 1000:.1f} km")
        if duration:
            bits.append(f"{round(duration / 60)} min")
        parts.append(" ".join(bits))
    text = "; ".join(parts) if parts else "none"
    return text if len(text) <= 190 else text[:187] + "..."


def fetch(ctx) -> dict:
    """Sync the skill's store from Garmin, and return `{"daily": [...]}` for the engine's episodes and facts."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    logging.disable(logging.CRITICAL)                  # the library logs the account name at debug level and up
    import garmin_monitor as gm
    from garminconnect import Garmin

    client = _client(ctx, Garmin)
    con = _open_store(ctx, gm)
    try:
        gm.backfill(client, con, days=DAYS)
        now = datetime.now()
        for back in range(RECENT - 1, -1, -1):
            d = (now - timedelta(days=back)).strftime("%Y-%m-%d")
            for step in (gm.fetch_daily_summary, gm.fetch_body_composition, gm.fetch_sleep, gm.fetch_activities,
                         gm.fetch_heart_rate, gm.fetch_hrv, gm.fetch_training_metrics):
                step(client, d, con)
            gm.reconcile_daily_with_activities(con, d)
        con.commit()
        yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        first = (now - timedelta(days=DAILY_DAYS)).strftime("%Y-%m-%d")
        return {"daily": _daily_rows(con, yesterday, first)}
    finally:
        con.close()
