#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Garmin health data: the local store, Garmin Connect fetchers, trend analysis and the AI context.

Adapted from a standalone Garmin bot for the `garmin` skill: the host sync (garmin-sync/sync.py)
fetches with it, the skill reads and analyses with it. The bot's Telegram sender, its own Claude
calls and its scheduler are left out: the assistant writes the analysis and delivers the report. No credentials live in this file.
"""
import json
import logging
import os
import sqlite3
import sys
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from statistics import mean, stdev

try:                       # only the host sync has it; the skill never talks to Garmin
    from garminconnect import Garmin
except ImportError:        # pragma: no cover
    Garmin = object

log = logging.getLogger("garmin_monitor")
# ═══════════════════════════════════════════════════════════════════════════════
#  DATABASE
# ═══════════════════════════════════════════════════════════════════════════════

def init_db(db_path):
    """Create tables if they don't exist."""
    con = sqlite3.connect(db_path)
    cur = con.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_summary (
            date             TEXT PRIMARY KEY,
            total_steps      INTEGER,
            daily_step_goal  INTEGER,
            total_distance_m REAL,
            total_kcal       REAL,
            active_kcal      REAL,
            bmr_kcal         REAL,
            highly_active_s  INTEGER,
            active_s         INTEGER,
            sedentary_s      INTEGER,
            moderate_intensity_min INTEGER,
            vigorous_intensity_min INTEGER,
            floors_ascended  REAL,
            floors_descended REAL,
            min_hr           INTEGER,
            max_hr           INTEGER,
            resting_hr       INTEGER,
            avg_rhr_7d       INTEGER,
            avg_stress       INTEGER,
            max_stress       INTEGER,
            stress_qualifier TEXT,
            body_battery_high INTEGER,
            body_battery_low  INTEGER,
            body_battery_latest INTEGER,
            avg_spo2         REAL,
            lowest_spo2      INTEGER,
            avg_respiration  REAL,
            fetched_at       TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS body_composition (
            date          TEXT PRIMARY KEY,
            weight        REAL,
            bmi           REAL,
            body_fat      REAL,
            body_water    REAL,
            bone_mass     REAL,
            muscle_mass   REAL,
            visceral_fat  REAL,
            metabolic_age REAL,
            physique_rating REAL,
            fetched_at    TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS sleep_data (
            date                TEXT PRIMARY KEY,
            sleep_start         TEXT,
            sleep_end           TEXT,
            total_sleep_min     REAL,
            deep_sleep_min      REAL,
            light_sleep_min     REAL,
            rem_sleep_min       REAL,
            awake_min           REAL,
            sleep_score         INTEGER,
            avg_sleep_stress    REAL,
            avg_respiration     REAL,
            avg_spo2            REAL,
            avg_hr_sleep        INTEGER,
            fetched_at          TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS activities (
            activity_id     INTEGER PRIMARY KEY,
            date            TEXT,
            name            TEXT,
            type_key        TEXT,
            distance_m      REAL,
            duration_s      REAL,
            calories        REAL,
            avg_hr          INTEGER,
            max_hr          INTEGER,
            avg_speed       REAL,
            elevation_gain  REAL,
            training_effect REAL,
            vo2max          REAL,
            fetched_at      TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS heart_rate (
            date         TEXT PRIMARY KEY,
            resting_hr   INTEGER,
            avg_rhr_7d   INTEGER,
            min_hr       INTEGER,
            max_hr       INTEGER,
            fetched_at   TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS hrv_data (
            date            TEXT PRIMARY KEY,
            weekly_avg      INTEGER,
            last_night      INTEGER,
            last_night_avg  INTEGER,
            last_night_high INTEGER,
            baseline_low    INTEGER,
            baseline_mid    INTEGER,
            baseline_high   INTEGER,
            status          TEXT,
            fetched_at      TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS training_metrics (
            date             TEXT PRIMARY KEY,
            vo2max_running   REAL,
            vo2max_cycling   REAL,
            training_readiness INTEGER,
            fitness_age      REAL,
            fetched_at       TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS recommendations_log (
            date    TEXT PRIMARY KEY,
            report  TEXT,
            sent_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_notes (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            note      TEXT NOT NULL,
            added_at  TEXT NOT NULL
        )
    """)

    # Daytime naps: one row per nap, filed under the nap's own calendar date; and the days Garmin was asked about.
    cur.execute("CREATE TABLE IF NOT EXISTS naps_asked (date TEXT PRIMARY KEY, naps INTEGER, fields TEXT, asked_at TEXT)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sleep_naps (
            date        TEXT NOT NULL,
            nap_start   TEXT NOT NULL,
            nap_end     TEXT,
            nap_min     REAL,
            feedback    TEXT,
            fetched_at  TEXT,
            PRIMARY KEY (date, nap_start)
        )
    """)

    con.commit()
    con.close()
    log.info("Database initialised at %s", db_path)


# ═══════════════════════════════════════════════════════════════════════════════
#  GARMIN DATA FETCHERS
# ═══════════════════════════════════════════════════════════════════════════════

def login_garmin(email: str, password: str, token_dir: Path) -> Garmin:
    """Authenticate to Garmin Connect with token caching."""
    token_dir.mkdir(exist_ok=True)
    client = Garmin(email=email, password=password)
    client.login(str(token_dir))
    log.info("Logged in to Garmin Connect as %s", email)
    return client


def safe_call(fn, *args, **kwargs):
    """Wrap API calls with error handling — return None on failure."""
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        log.warning("API call %s failed: %s", fn.__name__, e)
        return None


def fetch_daily_summary(client: Garmin, date_str: str, con: sqlite3.Connection):
    data = safe_call(client.get_user_summary, date_str)
    if not data:
        return
    cur = con.cursor()
    cur.execute("""
        INSERT OR REPLACE INTO daily_summary VALUES (
            ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
        )
    """, (
        date_str,
        data.get("totalSteps"),
        data.get("dailyStepGoal"),
        data.get("totalDistanceMeters"),
        data.get("totalKilocalories"),
        data.get("activeKilocalories"),
        data.get("bmrKilocalories"),
        data.get("highlyActiveSeconds"),
        data.get("activeSeconds"),
        data.get("sedentarySeconds"),
        data.get("moderateIntensityMinutes"),
        data.get("vigorousIntensityMinutes"),
        data.get("floorsAscended"),
        data.get("floorsDescended"),
        data.get("minHeartRate"),
        data.get("maxHeartRate"),
        data.get("restingHeartRate"),
        data.get("lastSevenDaysAvgRestingHeartRate"),
        data.get("averageStressLevel"),
        data.get("maxStressLevel"),
        data.get("stressQualifier"),
        data.get("bodyBatteryHighestValue"),
        data.get("bodyBatteryLowestValue"),
        data.get("bodyBatteryMostRecentValue"),
        data.get("averageSpo2"),
        data.get("lowestSpo2"),
        data.get("avgWakingRespirationValue"),
        datetime.now().isoformat(),
    ))
    con.commit()
    log.info("Saved daily summary for %s", date_str)


def fetch_body_composition(client: Garmin, date_str: str, con: sqlite3.Connection):
    data = safe_call(client.get_body_composition, date_str)
    if not data:
        return
    avg = data.get("totalAverage", {})
    # Also try dateWeightList for actual measurements
    weight_list = data.get("dateWeightList", [])
    weight = avg.get("weight")
    if weight and weight > 1000:  # Garmin returns grams
        weight = weight / 1000.0
    if weight_list:
        last = weight_list[-1]
        w = last.get("weight")
        if w and w > 1000:
            w = w / 1000.0
        if w:
            weight = w

    cur = con.cursor()
    cur.execute("""
        INSERT OR REPLACE INTO body_composition VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (
        date_str,
        weight,
        avg.get("bmi"),
        avg.get("bodyFat"),
        avg.get("bodyWater"),
        avg.get("boneMass"),
        _mass_kg(avg.get("muscleMass")),
        avg.get("visceralFat"),
        avg.get("metabolicAge"),
        avg.get("physiqueRating"),
        datetime.now().isoformat(),
    ))
    con.commit()
    log.info("Saved body composition for %s", date_str)


def _mass_kg(val):
    """Convert mass from grams to kg if needed."""
    if val is None:
        return None
    return val / 1000.0 if val > 500 else val


def fetch_sleep(client: Garmin, date_str: str, con: sqlite3.Connection):
    fetch_naps(client, date_str, con)
    data = safe_call(client.get_sleep_data, date_str)
    if not data:
        return
    ds = data.get("dailySleepDTO", {})
    if not ds:
        return

    cur = con.cursor()
    cur.execute("""
        INSERT OR REPLACE INTO sleep_data VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        date_str,
        ds.get("sleepStartTimestampLocal"),
        ds.get("sleepEndTimestampLocal"),
        _safe_div(ds.get("sleepTimeSeconds"), 60),
        _safe_div(ds.get("deepSleepSeconds"), 60),
        _safe_div(ds.get("lightSleepSeconds"), 60),
        _safe_div(ds.get("remSleepSeconds"), 60),
        _safe_div(ds.get("awakeSleepSeconds"), 60),
        ds.get("sleepScores", {}).get("overall", {}).get("value")
            if isinstance(ds.get("sleepScores"), dict) else None,
        ds.get("averageStressLevel"),
        ds.get("averageRespirationValue"),
        ds.get("averageSPO2Value"),
        ds.get("averageHeartRate"),
        datetime.now().isoformat(),
    ))
    con.commit()
    log.info("Saved sleep data for %s", date_str)


def _nap_time(n: dict, which: str) -> str | None:
    """A nap's start or end ("start"/"end") as local ISO time: Garmin sends it local, or GMT with an offset, as text or
    in milliseconds."""
    keys = {k.lower(): v for k, v in n.items() if which in k.lower() and v is not None}
    local = next((v for k, v in keys.items() if "local" in k), None)
    value = local if local is not None else next((v for k, v in keys.items() if "gmt" in k), None)
    if value is None:
        return None
    try:
        t = (datetime(1970, 1, 1) + timedelta(milliseconds=value) if isinstance(value, (int, float))
             else datetime.fromisoformat(str(value).replace("Z", "").split(".")[0]))
    except (ValueError, OverflowError):
        return None
    offset = next((v for k, v in keys.items() if "offset" in k and isinstance(v, (int, float))), 0)
    if local is None and offset:
        unit = 1 if abs(offset) >= 100_000 else 1000 if abs(offset) >= 900 else 60_000        # ms, seconds or minutes
        t += timedelta(milliseconds=offset * unit)
    return t.isoformat(timespec="seconds")


def save_naps(naps, con: sqlite3.Connection, date_str: str) -> int:
    """Store what Garmin's naps call returned for a day. Returns how many. The day is noted as asked, with the fields'
    names, so a change of Garmin's shows as naps counted but not stored."""
    if isinstance(naps, dict):
        naps = next((v for v in naps.values() if isinstance(v, list)), [])
    naps = [n for n in naps or [] if isinstance(n, dict)]
    now, saved = datetime.now().isoformat(), 0
    for n in naps:
        start, end = _nap_time(n, "start"), _nap_time(n, "end")
        if not start:
            continue
        secs = n.get("napTimeSec")
        minutes = (secs / 60 if isinstance(secs, (int, float)) else
                   (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() / 60 if end else None)
        con.execute("INSERT OR REPLACE INTO sleep_naps VALUES (?,?,?,?,?,?)",
                    (n.get("calendarDate") or start[:10], start, end or "", minutes, n.get("napFeedback"), now))
        saved += 1
    con.execute("INSERT OR REPLACE INTO naps_asked VALUES (?,?,?,?)",
                (date_str, len(naps), ",".join(sorted(naps[0])) if naps else "", now))
    con.commit()
    return saved


def fetch_naps(client: Garmin, date_str: str, con: sqlite3.Connection):
    """Naps have a call of their own: the night's answer does not have them."""
    naps = safe_call(client.get_naps, date_str)
    if naps is not None:
        save_naps(naps, con, date_str)


def backfill_naps(client: Garmin, con: sqlite3.Connection, days: int = 30):
    """The last days never asked for naps, once each."""
    asked = {r[0] for r in con.execute("SELECT date FROM naps_asked")}
    for i in range(days, 0, -1):
        d = (datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d")
        if d not in asked:
            fetch_naps(client, d, con)


def naps_for(con: sqlite3.Connection, dates) -> list:
    """Naps on the given dates, oldest first; [] when the table does not exist yet."""
    dates = list(dates)
    try:
        rows = con.execute(f"SELECT date, nap_start, nap_end, nap_min FROM sleep_naps WHERE date IN ({','.join('?' * len(dates))}) "
                           "ORDER BY nap_start", dates).fetchall()
    except sqlite3.OperationalError:
        return []
    return [{"date": d, "start": s, "end": e, "minutes": round(m) if m is not None else None} for d, s, e, m in rows]


def _safe_div(val, divisor):
    return val / divisor if val is not None else None


def fetch_activities(client: Garmin, date_str: str, con: sqlite3.Connection):
    activities = safe_call(client.get_activities_by_date, date_str, date_str)
    if not activities:
        return
    cur = con.cursor()
    for a in activities:
        cur.execute("""
            INSERT OR REPLACE INTO activities VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            a.get("activityId"),
            date_str,
            a.get("activityName"),
            a.get("activityType", {}).get("typeKey") if isinstance(a.get("activityType"), dict) else None,
            a.get("distance"),
            a.get("duration"),
            a.get("calories"),
            a.get("averageHR"),
            a.get("maxHR"),
            a.get("averageSpeed"),
            a.get("elevationGain"),
            a.get("trainingEffectLabel"),
            a.get("vO2MaxValue"),
            datetime.now().isoformat(),
        ))
    con.commit()
    log.info("Saved %d activities for %s", len(activities), date_str)


def reconcile_daily_with_activities(con: sqlite3.Connection, date_str: str):
    """Update daily_summary using activity data — Garmin's daily summary often
    misses activity peaks. Takes max(daily, activity) for max_hr and active_kcal,
    and ensures vigorous time reflects high-HR activity bouts."""
    cur = con.cursor()
    cur.execute("""
        SELECT MAX(max_hr), MIN(CASE WHEN avg_hr > 0 THEN avg_hr END),
               SUM(calories), SUM(duration_s)
        FROM activities WHERE date = ?
    """, (date_str,))
    row = cur.fetchone()
    if not row or row[0] is None:
        return

    act_max_hr, _, act_calories, _ = row

    cur.execute("SELECT max_hr, active_kcal FROM daily_summary WHERE date = ?", (date_str,))
    ds_row = cur.fetchone()
    if not ds_row:
        return

    ds_max_hr, ds_active_kcal = ds_row
    new_max_hr = max(act_max_hr or 0, ds_max_hr or 0) or None
    new_active_kcal = max(act_calories or 0, ds_active_kcal or 0) or None

    cur.execute("""
        UPDATE daily_summary SET max_hr = ?, active_kcal = ? WHERE date = ?
    """, (new_max_hr, new_active_kcal, date_str))
    con.commit()
    log.info("Reconciled %s: max_hr=%s, active_kcal=%s", date_str, new_max_hr, new_active_kcal)


def fetch_heart_rate(client: Garmin, date_str: str, con: sqlite3.Connection):
    data = safe_call(client.get_heart_rates, date_str)
    if not data:
        return
    cur = con.cursor()
    cur.execute("""
        INSERT OR REPLACE INTO heart_rate VALUES (?,?,?,?,?,?)
    """, (
        date_str,
        data.get("restingHeartRate"),
        data.get("lastSevenDaysAvgRestingHeartRate"),
        data.get("minHeartRate"),
        data.get("maxHeartRate"),
        datetime.now().isoformat(),
    ))
    con.commit()


def fetch_hrv(client: Garmin, date_str: str, con: sqlite3.Connection):
    data = safe_call(client.get_hrv_data, date_str)
    if not data:
        return
    s = data.get("hrvSummary", {})
    if not s:
        return
    baseline = s.get("baseline", {})
    cur = con.cursor()
    cur.execute("""
        INSERT OR REPLACE INTO hrv_data VALUES (?,?,?,?,?,?,?,?,?,?)
    """, (
        date_str,
        s.get("weeklyAvg"),
        s.get("lastNight"),
        s.get("lastNightAvg"),
        s.get("lastNight5MinHigh"),
        baseline.get("lowUpper"),
        baseline.get("balancedLow"),
        baseline.get("balancedUpper"),
        s.get("status"),
        datetime.now().isoformat(),
    ))
    con.commit()


def fetch_training_metrics(client: Garmin, date_str: str, con: sqlite3.Connection):
    max_met = safe_call(client.get_max_metrics, date_str)
    readiness = safe_call(client.get_training_readiness, date_str)
    fitness_age = safe_call(client.get_fitnessage_data, date_str)

    vo2_run = None
    vo2_cycle = None
    if max_met and isinstance(max_met, list):
        for m in max_met:
            sport = m.get("sport")
            vo2 = m.get("generic", {}).get("vo2MaxPreciseValue") if isinstance(m.get("generic"), dict) else None
            if sport == "RUNNING":
                vo2_run = vo2
            elif sport == "CYCLING":
                vo2_cycle = vo2

    tr_score = None
    if readiness and isinstance(readiness, list) and len(readiness) > 0:
        tr_score = readiness[0].get("score")
    elif readiness and isinstance(readiness, dict):
        tr_score = readiness.get("score")

    fa = None
    if fitness_age and isinstance(fitness_age, dict):
        fa = fitness_age.get("fitnessAge")

    cur = con.cursor()
    cur.execute("""
        INSERT OR REPLACE INTO training_metrics VALUES (?,?,?,?,?,?)
    """, (
        date_str, vo2_run, vo2_cycle, tr_score, fa,
        datetime.now().isoformat(),
    ))
    con.commit()


# ═══════════════════════════════════════════════════════════════════════════════
#  HISTORICAL DATA HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

def get_history(con: sqlite3.Connection, table: str, column: str, days: int = 30):
    """Return last N days of a numeric column as list of (date, value)."""
    cur = con.cursor()
    cur.execute(f"""
        SELECT date, {column} FROM {table}
        WHERE {column} IS NOT NULL
        ORDER BY date DESC LIMIT ?
    """, (days,))
    return [(r[0], r[1]) for r in cur.fetchall()]


def trend_arrow(values: list) -> str:
    """Return trend emoji based on last 3-7 values."""
    if len(values) < 2:
        return "➡️"
    recent = values[:3]
    older = values[3:7] if len(values) > 3 else values[1:]
    r_avg = mean(recent)
    o_avg = mean(older)
    diff_pct = ((r_avg - o_avg) / o_avg * 100) if o_avg else 0
    if diff_pct > 3:
        return "📈"
    elif diff_pct < -3:
        return "📉"
    return "➡️"


def calc_stats(values: list) -> dict:
    """Mean, std, min, max for a list of numbers."""
    if not values:
        return {"mean": None, "std": None, "min": None, "max": None}
    return {
        "mean": round(mean(values), 1),
        "std": round(stdev(values), 1) if len(values) > 1 else 0,
        "min": round(min(values), 1),
        "max": round(max(values), 1),
    }


# ═══════════════════════════════════════════════════════════════════════════════
#  ANALYSIS & RECOMMENDATIONS ENGINE
# ═══════════════════════════════════════════════════════════════════════════════

def _build_time_context(now: datetime = None) -> str:
    """Build a time-of-day note for AI prompts so they don't misread partial-day data."""
    now = now or datetime.now()
    hour = now.hour
    if hour < 11:
        phase = "early morning"
        note = ("Today's daily_summary reflects ONLY a few hours since midnight. "
                "Low step count, low active calories, low intensity minutes, and a modest body battery drop "
                "are EXPECTED at this time and do NOT indicate a problem. "
                "Use yesterday's full-day data for any same-day-vs-history comparisons of accumulation metrics.")
    elif hour < 14:
        phase = "midday"
        note = ("Today's daily_summary covers roughly half a day. "
                "Step count, active calories, and intensity minutes are not yet comparable to full-day historical averages. "
                "Treat them as in-progress, not as final low values.")
    elif hour < 19:
        phase = "afternoon"
        note = ("Today's daily_summary is mostly complete but evening activity may still occur. "
                "Accumulation metrics (steps, active kcal) may still grow before midnight.")
    else:
        phase = "evening"
        note = "Today's daily_summary is essentially final for the day."
    return f"Current local time: {now.strftime('%Y-%m-%d %H:%M')} ({phase}). {note}"


def _effective_summary_date(today_str: str, now: datetime = None) -> str:
    """Return the date to use for daily-summary metrics.

    Reports running before noon represent the previous 24 hours. Today's
    daily_summary at 8am only contains midnight-to-now (no activity, no real
    stats), so we use yesterday's complete day instead. After noon, today is
    accumulated enough to be meaningful.
    """
    now = now or datetime.now()
    if now.hour < 12:
        return (datetime.strptime(today_str, '%Y-%m-%d') - timedelta(days=1)).strftime('%Y-%m-%d')
    return today_str


def _weekly_activity_count(con, today_str, weeks=1):
    """Count activities in the last N weeks."""
    cur = con.cursor()
    start = (datetime.strptime(today_str, '%Y-%m-%d') - timedelta(weeks=weeks)).strftime('%Y-%m-%d')
    cur.execute("SELECT COUNT(*) FROM activities WHERE date >= ? AND date <= ?", (start, today_str))
    return cur.fetchone()[0]


def _weekly_avg(values, n=7):
    """Mean of first N values or None."""
    subset = values[:n]
    return mean(subset) if subset else None


def _pct_change(current, baseline):
    """Percentage change from baseline."""
    if not baseline:
        return 0
    return ((current - baseline) / baseline) * 100


def _day_of_week_pattern(con, table, column, today_str, weeks_back=12):
    """Get average value for the same weekday over past weeks."""
    cur = con.cursor()
    dow = datetime.strptime(today_str, '%Y-%m-%d').strftime('%w')  # 0=Sun
    cur.execute(f"""
        SELECT AVG({column}) FROM {table}
        WHERE strftime('%w', date) = ? AND {column} IS NOT NULL
        AND date >= date(?, '-{weeks_back * 7} days') AND date < ?
    """, (dow, today_str, today_str))
    row = cur.fetchone()
    return row[0] if row and row[0] else None


def analyse_and_recommend(con: sqlite3.Connection, today: str) -> str:
    """
    Build a personalised report: compact data snapshot + deep cross-metric
    insights + extensive actionable recommendations.
    Compares today against 7d, 30d, 90d, and yearly rolling windows.
    """
    sections = []
    recommendations = []
    alerts = []
    insights = []

    cur = con.cursor()

    # ── Load today's data ─────────────────────────────────────────────────
    def _load_row(table, date_val):
        cur.execute(f"SELECT * FROM {table} WHERE date = ?", (date_val,))
        row = cur.fetchone()
        cols = [d[0] for d in cur.description] if row else []
        return dict(zip(cols, row)) if row else {}

    # Morning reports (before noon) reflect the last 24h, so daily metrics
    # come from yesterday's complete day rather than today's sparse early hours.
    # Sleep/HRV stay on today since Garmin files them under wake date.
    summary_date = _effective_summary_date(today)
    yesterday = (datetime.strptime(today, '%Y-%m-%d') - timedelta(days=1)).strftime('%Y-%m-%d')

    ds = _load_row("daily_summary", summary_date)
    bc = _load_row("body_composition", summary_date)
    sl = _load_row("sleep_data", today)
    hrv = _load_row("hrv_data", today)
    tm = _load_row("training_metrics", summary_date)

    if not bc.get("weight"):
        cur.execute("SELECT * FROM body_composition WHERE weight IS NOT NULL ORDER BY date DESC LIMIT 1")
        r = cur.fetchone()
        if r:
            bc = dict(zip([d[0] for d in cur.description], r))

    # Activities from the last 24h: union of yesterday + today
    cur.execute("SELECT * FROM activities WHERE date IN (?, ?) ORDER BY date DESC", (today, yesterday))
    act_rows = cur.fetchall()
    act_cols = [d[0] for d in cur.description] if act_rows else []
    activities = [dict(zip(act_cols, r)) for r in act_rows]

    # Peak HR over the last 24h — afternoon reports otherwise miss yesterday's
    # evening activity peak. Combine daily_summary peaks + all activity peaks.
    cur.execute("""
        SELECT MAX(v) FROM (
            SELECT max_hr AS v FROM daily_summary WHERE date IN (?, ?)
            UNION ALL
            SELECT max_hr FROM activities WHERE date IN (?, ?)
        ) WHERE v IS NOT NULL
    """, (today, yesterday, today, yesterday))
    peak_24h = cur.fetchone()[0]
    if peak_24h:
        ds["max_hr"] = peak_24h

    # ── Load history (up to 365 days) ─────────────────────────────────────
    hist = {}
    for tbl, col in [
        ("daily_summary", "total_steps"), ("daily_summary", "avg_stress"),
        ("daily_summary", "resting_hr"), ("daily_summary", "body_battery_high"),
        ("daily_summary", "body_battery_low"), ("daily_summary", "avg_spo2"),
        ("daily_summary", "active_kcal"), ("daily_summary", "sedentary_s"),
        ("daily_summary", "moderate_intensity_min"), ("daily_summary", "vigorous_intensity_min"),
        ("body_composition", "weight"), ("body_composition", "body_fat"),
        ("body_composition", "muscle_mass"), ("body_composition", "visceral_fat"),
        ("sleep_data", "sleep_score"), ("sleep_data", "total_sleep_min"),
        ("sleep_data", "deep_sleep_min"), ("sleep_data", "rem_sleep_min"),
        ("sleep_data", "awake_min"), ("sleep_data", "avg_hr_sleep"),
        ("hrv_data", "last_night_avg"), ("hrv_data", "weekly_avg"),
    ]:
        hist[col] = [v for _, v in get_history(con, tbl, col, 365)]

    # Convenience aliases
    step_vals = hist["total_steps"]
    stress_vals = hist["avg_stress"]
    rhr_vals = hist["resting_hr"]
    bb_hi = hist["body_battery_high"]
    bb_lo = hist["body_battery_low"]
    weight_vals = hist["weight"]
    fat_vals = hist["body_fat"]
    muscle_vals = hist["muscle_mass"]
    sleep_score_vals = hist["sleep_score"]
    sleep_min_vals = hist["total_sleep_min"]
    deep_vals = hist["deep_sleep_min"]
    rem_vals = hist["rem_sleep_min"]
    awake_vals = hist["awake_min"]
    hrv_vals = hist["last_night_avg"]
    spo2_vals = hist["avg_spo2"]
    active_kcal_vals = hist["active_kcal"]
    sedentary_vals = hist["sedentary_s"]
    sleep_hr_vals = hist["avg_hr_sleep"]
    mod_int_vals = hist["moderate_intensity_min"]
    vig_int_vals = hist["vigorous_intensity_min"]
    visceral_vals = hist["visceral_fat"]

    day_count = len(step_vals)

    # ── 1. HEADER ─────────────────────────────────────────────────────────
    window_note = ""
    if summary_date != today:
        window_note = f"  •  📊 24h window through {summary_date}"
    sections.append(f"🏋️ *GARMIN DAILY HEALTH REPORT*\n📅 {today}{window_note}  •  {day_count} days tracked")

    # ── 2. COMPACT SNAPSHOT (key numbers only) ────────────────────────────
    snap = []
    if bc.get("weight"):
        w = bc["weight"]
        snap.append(f"⚖️ {w:.1f}kg {trend_arrow(weight_vals)}")
    if bc.get("body_fat"):
        snap.append(f"🔥 {bc['body_fat']:.1f}% fat {trend_arrow(fat_vals)}")
    if bc.get("muscle_mass"):
        snap.append(f"💪 {bc['muscle_mass']:.1f}kg muscle {trend_arrow(muscle_vals)}")
    if ds.get("total_steps"):
        goal = ds.get("daily_step_goal", 10000)
        snap.append(f"👣 {ds['total_steps']:,} steps ({int(ds['total_steps']/goal*100)}%)")
    if sl.get("total_sleep_min"):
        snap.append(f"🛏 {sl['total_sleep_min']/60:.1f}h sleep (score: {sl.get('sleep_score', '?')})")
    _naps = naps_for(con, (yesterday, today))
    _nap_total = sum(n["minutes"] or 0 for n in _naps)
    if _nap_total:
        snap.append(f"😴 +{_nap_total:.0f} min nap{'s' if len(_naps) > 1 else ''} (24h)")
    if ds.get("resting_hr"):
        snap.append(f"❤️ RHR {ds['resting_hr']} bpm {trend_arrow(rhr_vals)}")
    if ds.get("max_hr"):
        snap.append(f"💥 Peak HR {ds['max_hr']} bpm")
    if hrv.get("last_night_avg"):
        snap.append(f"📊 HRV {hrv['last_night_avg']}ms ({hrv.get('status', '?')})")
    if ds.get("avg_stress"):
        snap.append(f"😤 Stress {ds['avg_stress']} ({ds.get('stress_qualifier', '')})")
    if ds.get("body_battery_high") is not None:
        snap.append(f"🔋 BB {ds.get('body_battery_low','?')}→{ds['body_battery_high']}→{ds.get('body_battery_latest','?')}")
    if ds.get("avg_spo2"):
        snap.append(f"🫁 SpO2 {ds['avg_spo2']:.0f}%")
    if activities:
        for a in activities:
            n = a.get("name", "Activity")
            d = f"{a['duration_s']/60:.0f}min" if a.get("duration_s") else ""
            snap.append(f"🏃 {n} {d}")
    if tm.get("training_readiness"):
        snap.append(f"✅ Readiness {tm['training_readiness']}")

    sections.append("*━━━ TODAY ━━━*\n" + "  |  ".join(snap[:6]) + "\n" + "  |  ".join(snap[6:]))

    # ══════════════════════════════════════════════════════════════════════
    #  CROSS-METRIC INSIGHTS (the main section)
    # ══════════════════════════════════════════════════════════════════════

    # --- Recovery State Analysis ---
    recovery_signals = 0
    recovery_total = 0
    if ds.get("resting_hr") and len(rhr_vals) >= 7:
        rhr_avg7 = _weekly_avg(rhr_vals)
        if ds["resting_hr"] > rhr_avg7 + 3:
            recovery_signals += 1
        recovery_total += 1
    if hrv.get("last_night_avg") and len(hrv_vals) >= 7:
        hrv_avg7 = _weekly_avg(hrv_vals)
        if hrv["last_night_avg"] < hrv_avg7 * 0.85:
            recovery_signals += 1
        recovery_total += 1
    if ds.get("body_battery_high") and len(bb_hi) >= 7:
        bb_avg7 = _weekly_avg(bb_hi)
        if ds["body_battery_high"] < bb_avg7 * 0.8:
            recovery_signals += 1
        recovery_total += 1
    if sl.get("sleep_score") and len(sleep_score_vals) >= 7:
        ss_avg7 = _weekly_avg(sleep_score_vals)
        if sl["sleep_score"] < ss_avg7 * 0.85:
            recovery_signals += 1
        recovery_total += 1

    if recovery_total >= 2:
        if recovery_signals == 0:
            insights.append("✅ *Recovery: STRONG* — All autonomic markers (RHR, HRV, BB, sleep) are at or above your personal baselines. Your body is well-recovered.")
        elif recovery_signals == 1:
            insights.append("🟡 *Recovery: FAIR* — One marker slightly off baseline. Nothing alarming, but listen to your body during training today.")
        elif recovery_signals >= 2:
            details = []
            if ds.get("resting_hr") and len(rhr_vals) >= 7 and ds["resting_hr"] > _weekly_avg(rhr_vals) + 3:
                details.append(f"RHR elevated ({ds['resting_hr']} vs {_weekly_avg(rhr_vals):.0f} avg)")
            if hrv.get("last_night_avg") and len(hrv_vals) >= 7 and hrv["last_night_avg"] < _weekly_avg(hrv_vals) * 0.85:
                details.append(f"HRV depressed ({hrv['last_night_avg']} vs {_weekly_avg(hrv_vals):.0f} avg)")
            if ds.get("body_battery_high") and len(bb_hi) >= 7 and ds["body_battery_high"] < _weekly_avg(bb_hi) * 0.8:
                details.append(f"BB low peak ({ds['body_battery_high']} vs {_weekly_avg(bb_hi):.0f} avg)")
            insights.append(f"🔴 *Recovery: POOR* — {recovery_signals}/{recovery_total} markers flagged: {', '.join(details)}. Strong signal for a rest or very light day.")

    # --- Sleep ↔ Next-Day Performance ---
    if sl.get("total_sleep_min") and ds.get("avg_stress") and len(sleep_min_vals) >= 14:
        sleep_h = sl["total_sleep_min"] / 60
        sleep_avg = mean(sleep_min_vals[:30]) / 60 if sleep_min_vals else 7
        stress_avg30 = _weekly_avg(stress_vals, 30) if stress_vals else 30

        if sleep_h < sleep_avg - 1 and ds["avg_stress"] > stress_avg30 * 1.15:
            insights.append(f"🔗 *Sleep → Stress link*: You slept {sleep_h:.1f}h (vs {sleep_avg:.1f}h avg) and stress is elevated ({ds['avg_stress']} vs {stress_avg30:.0f} avg). Short sleep consistently drives higher daytime cortisol.")
        elif sleep_h > sleep_avg + 0.5 and ds["avg_stress"] < stress_avg30 * 0.85:
            insights.append(f"🔗 *Sleep → Stress link*: Extra sleep ({sleep_h:.1f}h vs {sleep_avg:.1f}h) correlating with lower stress ({ds['avg_stress']} vs {stress_avg30:.0f}). Your body benefits from the extra rest.")

    # --- Deep Sleep ↔ Body Battery Recovery ---
    if sl.get("deep_sleep_min") and ds.get("body_battery_high") and len(deep_vals) >= 7 and len(bb_hi) >= 7:
        deep_h = sl["deep_sleep_min"] / 60
        deep_avg = mean(deep_vals[:30]) / 60 if len(deep_vals) >= 7 else 1.5
        bb_peak = ds["body_battery_high"]
        bb_avg = _weekly_avg(bb_hi)
        if deep_h < deep_avg * 0.7 and bb_peak < bb_avg * 0.85:
            insights.append(f"🔗 *Deep sleep → Recovery*: Low deep sleep ({deep_h:.1f}h vs {deep_avg:.1f}h avg) limiting body battery recovery ({bb_peak} vs {bb_avg:.0f} avg). Deep sleep is when growth hormone peaks and tissue repairs.")

    # --- Sleep Quality Trend (7d vs 30d vs 90d) ---
    if len(sleep_score_vals) >= 30:
        ss7 = mean(sleep_score_vals[:7])
        ss30 = mean(sleep_score_vals[:30])
        ss90 = mean(sleep_score_vals[:90]) if len(sleep_score_vals) >= 90 else ss30
        if ss7 < ss30 - 5:
            insights.append(f"📉 *Sleep quality declining*: 7d avg {ss7:.0f} vs 30d avg {ss30:.0f} (90d: {ss90:.0f}). This week is below your norm — check for pattern changes.")
        elif ss7 > ss30 + 5:
            insights.append(f"📈 *Sleep quality improving*: 7d avg {ss7:.0f} vs 30d avg {ss30:.0f}. Whatever you changed this week is working.")

    # --- Body Composition Trajectory (7d vs 30d vs 90d) ---
    if len(weight_vals) >= 30:
        w7 = mean(weight_vals[:7])
        w30 = mean(weight_vals[:30])
        w90 = mean(weight_vals[:90]) if len(weight_vals) >= 90 else w30
        delta_monthly = w7 - w30
        delta_quarterly = w7 - w90
        bc_line = f"📊 *Body comp trajectory*: Weight 7d={w7:.1f} / 30d={w30:.1f} / 90d={w90:.1f} ({delta_monthly:+.1f} kg/mo, {delta_quarterly:+.1f} kg/qtr)"

        if len(fat_vals) >= 30 and len(muscle_vals) >= 30:
            f7 = mean(fat_vals[:7])
            f30 = mean(fat_vals[:30])
            m7 = mean(muscle_vals[:7])
            m30 = mean(muscle_vals[:30])
            if f7 < f30 and m7 > m30:
                bc_line += ". RECOMP in progress: fat ↓ muscle ↑ — keep it up!"
            elif f7 > f30 and m7 < m30:
                bc_line += ". Unfavorable shift: fat ↑ muscle ↓ — review training volume and protein."
            elif f7 < f30 and m7 < m30:
                bc_line += ". Cutting pattern: both fat and muscle declining — ensure sufficient protein to preserve muscle."
            elif f7 > f30 and m7 > m30:
                bc_line += ". Bulking pattern: both rising. If intentional, ensure fat gain stays proportional."
        insights.append(bc_line)

    # --- Activity Consistency & Load ---
    act_7d = _weekly_activity_count(con, today, 1)
    act_30d = _weekly_activity_count(con, today, 4)
    act_90d = _weekly_activity_count(con, today, 13)
    if act_30d > 0:
        weekly_rate_30d = act_30d / 4
        weekly_rate_90d = act_90d / 13 if act_90d else weekly_rate_30d
        insights.append(f"🏃 *Training load*: This week {act_7d} sessions | 30d avg {weekly_rate_30d:.1f}/wk | 90d avg {weekly_rate_90d:.1f}/wk")
        if act_7d == 0 and weekly_rate_30d >= 2:
            insights.append("⚠️ *Zero sessions this week* vs your usual {:.1f}/wk. Detraining starts after ~10 days of inactivity.".format(weekly_rate_30d))
        elif act_7d > weekly_rate_30d * 1.5 and weekly_rate_30d >= 2:
            insights.append(f"⚠️ *Training spike*: {act_7d} sessions this week vs {weekly_rate_30d:.1f} avg. Rapid load increases raise injury risk — follow the 10% rule.")

    # --- Stress ↔ Activity Pattern ---
    if ds.get("avg_stress") and len(stress_vals) >= 14:
        s7 = mean(stress_vals[:7])
        s30 = mean(stress_vals[:30]) if len(stress_vals) >= 30 else s7
        if s7 > s30 * 1.2:
            if act_7d < 2:
                insights.append(f"🔗 *Stress ↔ Activity*: Stress trending up (7d: {s7:.0f} vs 30d: {s30:.0f}) with low activity ({act_7d} sessions). Exercise is the most potent natural stress reducer.")
            else:
                insights.append(f"🔗 *Stress ↔ Activity*: Stress rising (7d: {s7:.0f} vs 30d: {s30:.0f}) despite activity. The source may be external (work, life). Consider mindfulness or schedule adjustments.")

    # --- Sedentary Time ↔ Weight ---
    if ds.get("sedentary_s") and len(sedentary_vals) >= 7:
        sed_h = ds["sedentary_s"] / 3600
        sed_avg = mean(sedentary_vals[:30]) / 3600 if len(sedentary_vals) >= 7 else sed_h
        if sed_h > 14:
            insights.append(f"🪑 *Sedentary alert*: {sed_h:.1f}h sitting today (avg {sed_avg:.1f}h). Prolonged sitting impairs insulin sensitivity regardless of exercise. Set hourly movement reminders.")
        if len(weight_vals) >= 30 and len(sedentary_vals) >= 30:
            # Check if high sedentary weeks correlate with weight gain
            recent_sed = mean(sedentary_vals[:14]) / 3600
            older_sed = mean(sedentary_vals[14:30]) / 3600 if len(sedentary_vals) >= 30 else recent_sed
            if recent_sed > older_sed + 1 and len(weight_vals) >= 14:
                w_recent = mean(weight_vals[:14])
                w_older = mean(weight_vals[14:30]) if len(weight_vals) >= 30 else w_recent
                if w_recent > w_older + 0.3:
                    insights.append(f"🔗 *Sedentary ↔ Weight*: Sitting time up {recent_sed - older_sed:.1f}h/day vs 2 weeks ago, weight up {w_recent - w_older:.1f}kg. NEAT (non-exercise activity) accounts for 15-30% of daily calories.")

    # --- RHR Long-Term Trend (cardiovascular fitness proxy) ---
    if len(rhr_vals) >= 90:
        rhr_30 = mean(rhr_vals[:30])
        rhr_90 = mean(rhr_vals[:90])
        rhr_180 = mean(rhr_vals[:180]) if len(rhr_vals) >= 180 else rhr_90
        if rhr_30 < rhr_90 - 2:
            insights.append(f"📈 *Cardio fitness improving*: RHR trending down (30d: {rhr_30:.0f} vs 90d: {rhr_90:.0f} vs 180d: {rhr_180:.0f}). Lower RHR = stronger, more efficient heart.")
        elif rhr_30 > rhr_90 + 2:
            insights.append(f"📉 *Cardio fitness declining*: RHR trending up (30d: {rhr_30:.0f} vs 90d: {rhr_90:.0f}). Could indicate detraining, chronic stress, or lifestyle changes.")

    # --- HRV Baseline Shift ---
    if len(hrv_vals) >= 90:
        hrv_30 = mean(hrv_vals[:30])
        hrv_90 = mean(hrv_vals[:90])
        pct = _pct_change(hrv_30, hrv_90)
        if pct > 10:
            insights.append(f"📈 *HRV baseline rising*: +{pct:.0f}% (30d: {hrv_30:.0f} vs 90d: {hrv_90:.0f}). Your autonomic nervous system resilience is improving — sign of better fitness and recovery capacity.")
        elif pct < -10:
            insights.append(f"📉 *HRV baseline dropping*: {pct:.0f}% (30d: {hrv_30:.0f} vs 90d: {hrv_90:.0f}). Sustained decline suggests accumulating stress, overtraining, or lifestyle deterioration.")

    # --- Day-of-Week Pattern ---
    dow_sleep = _day_of_week_pattern(con, "sleep_data", "total_sleep_min", today)
    if dow_sleep and sl.get("total_sleep_min"):
        dow_name = datetime.strptime(today, '%Y-%m-%d').strftime('%A')
        diff = sl["total_sleep_min"] / 60 - dow_sleep / 60
        if abs(diff) > 0.5:
            insights.append(f"📅 *{dow_name} pattern*: You typically sleep {dow_sleep/60:.1f}h on {dow_name}s. Today: {sl['total_sleep_min']/60:.1f}h ({diff:+.1f}h vs your {dow_name} average).")

    # --- SpO2 + Sleep HR Cross-check ---
    if ds.get("avg_spo2") and sl.get("avg_hr_sleep") and len(spo2_vals) >= 14 and len(sleep_hr_vals) >= 14:
        spo2_now = ds["avg_spo2"]
        spo2_avg = mean(spo2_vals[:30])
        sleep_hr_now = sl["avg_hr_sleep"]
        sleep_hr_avg = mean(sleep_hr_vals[:30])
        if spo2_now < spo2_avg - 2 and sleep_hr_now > sleep_hr_avg + 3:
            insights.append(f"🔗 *SpO2 ↔ Sleep HR*: Lower SpO2 ({spo2_now:.0f}% vs {spo2_avg:.0f}% avg) with elevated sleep HR ({sleep_hr_now} vs {sleep_hr_avg:.0f}). Your heart is working harder to oxygenate — possible congestion, altitude, or respiratory issue.")

    # --- Visceral Fat Trend ---
    if len(visceral_vals) >= 30:
        vf7 = mean(visceral_vals[:7])
        vf30 = mean(visceral_vals[:30])
        vf90 = mean(visceral_vals[:90]) if len(visceral_vals) >= 90 else vf30
        if vf7 > vf30 + 0.5:
            insights.append(f"⚠️ *Visceral fat rising*: 7d avg {vf7:.1f} vs 30d avg {vf30:.1f}. Visceral fat is the most metabolically dangerous fat type — linked to cardiovascular disease and insulin resistance.")

    # --- Activity Type Diversity ---
    if act_30d > 0:
        cur.execute("""
            SELECT type_key, COUNT(*) as cnt FROM activities
            WHERE date >= date(?, '-30 days') AND date <= ? AND type_key IS NOT NULL
            GROUP BY type_key ORDER BY cnt DESC
        """, (today, today))
        type_rows = cur.fetchall()
        if type_rows:
            types = [f"{r[0]}({r[1]})" for r in type_rows]
            if len(type_rows) == 1:
                insights.append(f"🎯 *Training variety*: Only {type_rows[0][0]} in 30 days ({type_rows[0][1]}x). Cross-training reduces injury risk and builds more complete fitness.")
            else:
                insights.append(f"🎯 *Training mix (30d)*: {', '.join(types)}")

    # --- Intensity Minutes Weekly Compliance ---
    if len(mod_int_vals) >= 7 and len(vig_int_vals) >= 7:
        weekly_mod = sum(mod_int_vals[:7]) if mod_int_vals[:7] else 0
        weekly_vig = sum(vig_int_vals[:7]) if vig_int_vals[:7] else 0
        weekly_total = weekly_mod + weekly_vig * 2
        pct_of_goal = int(weekly_total / 150 * 100)
        insights.append(f"⏱ *Weekly intensity*: {weekly_total} min ({pct_of_goal}% of 150-min WHO goal) — Moderate: {weekly_mod}, Vigorous: {weekly_vig}")

    if insights:
        sections.append("*━━━ 🔬 CROSS-METRIC INSIGHTS ━━━*\n" + "\n".join(insights))

    # ══════════════════════════════════════════════════════════════════════
    #  ALERTS
    # ══════════════════════════════════════════════════════════════════════
    if ds.get("resting_hr") and len(rhr_vals) >= 7 and ds["resting_hr"] > _weekly_avg(rhr_vals) + 7:
        alerts.append("⚠️ RHR significantly elevated ({} vs {:.0f} avg). Consider: illness, overtraining, dehydration, or alcohol last night.".format(ds["resting_hr"], _weekly_avg(rhr_vals)))
    if ds.get("avg_spo2") and ds["avg_spo2"] < 92:
        alerts.append("🚨 Average SpO2 at {}% — abnormally low. Consult a doctor if this recurs.".format(int(ds["avg_spo2"])))
    if sl.get("total_sleep_min") and sl["total_sleep_min"] < 300:
        alerts.append("⚠️ Critical sleep deficit ({:.1f}h). Cognitive function, immune system, and hormonal balance are all compromised.".format(sl["total_sleep_min"]/60))
    if bc.get("body_fat") and bc["body_fat"] < 8:
        alerts.append("⚠️ Body fat critically low ({:.1f}%). Risk of hormonal disruption, immune suppression, and bone density loss.".format(bc["body_fat"]))
    if bc.get("visceral_fat") and bc["visceral_fat"] > 13:
        alerts.append("⚠️ Visceral fat high ({:.0f}). Major metabolic risk factor — cardio + dietary intervention recommended.".format(bc["visceral_fat"]))

    if alerts:
        sections.append("*━━━ 🚨 ALERTS ━━━*\n" + "\n".join(alerts))

    # ══════════════════════════════════════════════════════════════════════
    #  RECOMMENDATIONS (extensive)
    # ══════════════════════════════════════════════════════════════════════

    # --- Sleep recommendations ---
    if sl.get("total_sleep_min"):
        sleep_h = sl["total_sleep_min"] / 60
        if sleep_h < 6:
            recommendations.append("🛏 *Sleep — critical*: Only {:.1f}h. Tonight: no caffeine after noon, dim lights at 8pm, phone in another room. Sleep is the single highest-leverage health input.".format(sleep_h))
        elif sleep_h < 7:
            recommendations.append("🛏 *Sleep — below target*: {:.1f}h. Aim for 7-9h. Consider moving bedtime 30 min earlier this week.".format(sleep_h))

        deep_h = (sl.get("deep_sleep_min") or 0) / 60
        rem_h = (sl.get("rem_sleep_min") or 0) / 60
        awake_h = (sl.get("awake_min") or 0) / 60

        if deep_h < 0.75 and len(deep_vals) >= 7:
            deep_avg = mean(deep_vals[:7]) / 60
            recommendations.append("🌊 *Deep sleep low* ({:.1f}h vs {:.1f}h avg). Optimise: room temp 18°C, no alcohol 3h before bed, resistance training earlier in the day, magnesium glycinate before bed.".format(deep_h, deep_avg))
        if rem_h < 0.75:
            recommendations.append("🧠 *REM sleep low* ({:.1f}h). REM consolidates memories and regulates emotions. Avoid: late alcohol, antihistamines, and blue light. Consider consistent wake time.".format(rem_h))
        if awake_h > 1.0:
            recommendations.append("😵 *Excessive wake time* ({:.1f}h during sleep). Possible causes: caffeine, stress rumination, sleep apnea, or uncomfortable sleep environment.".format(awake_h))

        if len(sleep_score_vals) >= 7:
            ss_7d = mean(sleep_score_vals[:7])
            if ss_7d < 55:
                recommendations.append("💤 *Sleep quality poor (7d avg: {:.0f})*. Full sleep audit recommended: consistent schedule (±30min), cool/dark/quiet room, no screens 1h pre-bed, limit fluids 2h before.".format(ss_7d))

    # --- Weight & Body Composition ---
    if bc.get("weight") and len(weight_vals) >= 7:
        w = bc["weight"]
        w7 = mean(weight_vals[:7])
        w30 = mean(weight_vals[:30]) if len(weight_vals) >= 30 else w7
        if w > w7 + 0.5:
            recommendations.append("⚖️ *Weight trending up* (+{:.1f}kg vs 7d avg). Check: water retention? caloric surplus? reduced activity? Focus on protein-first meals and movement.".format(w - w7))
        elif w < w7 - 0.5:
            recommendations.append("⚖️ *Weight trending down* ({:.1f}kg vs 7d avg). If unintentional, check caloric intake. If cutting, ensure adequate protein (1.6-2.2g/kg) to preserve muscle.".format(w - w7))

    if bc.get("body_fat"):
        bf = bc["body_fat"]
        if bf > 25:
            recommendations.append("🔥 *Body fat elevated* ({:.1f}%). Priority: zone-2 cardio (3-5x/week, 30-60min), reduce processed carbs, increase vegetable intake. Focus on sustainable 0.5kg/week deficit.".format(bf))
        elif 20 < bf <= 25:
            recommendations.append("🔥 *Body fat moderate* ({:.1f}%). You're in a reasonable range. For improvement: add 2-3 strength sessions/week and focus on protein timing around workouts.".format(bf))

    if bc.get("muscle_mass") and len(muscle_vals) >= 7:
        mm = bc["muscle_mass"]
        mm7 = mean(muscle_vals[:7])
        if mm < mm7 - 0.3:
            recommendations.append("💪 *Muscle mass declining* ({:.1f} vs {:.1f} avg). Action: increase protein to 2g/kg bodyweight, add progressive overload in resistance training, ensure caloric adequacy.".format(mm, mm7))
        elif mm > mm7 + 0.2:
            recommendations.append("💪 *Muscle mass increasing* ({:.1f} vs {:.1f} avg). Great progress! Maintain current training stimulus and nutrition.".format(mm, mm7))

    # --- Heart & Recovery ---
    if ds.get("resting_hr") and len(rhr_vals) >= 7:
        rhr = ds["resting_hr"]
        rhr_avg = _weekly_avg(rhr_vals)
        if rhr > rhr_avg + 5:
            recommendations.append("❤️ *RHR elevated* ({} vs {:.0f} avg). Priority today: hydrate well (2-3L), take a rest day or do light walking only, go to bed 30min early. If persists 3+ days, check for illness.".format(rhr, rhr_avg))
        if rhr > 70:
            recommendations.append("❤️ *Resting HR above 70* ({}). Long-term target: <60bpm. Most effective: consistent aerobic exercise (150+ min/week zone-2), stress management, and adequate sleep.".format(rhr))

    if hrv.get("status") in ("LOW", "UNBALANCED"):
        recommendations.append("📊 *HRV {} — recovery mode*. Prioritise parasympathetic activation: slow breathing (5.5 breaths/min), cold face immersion, gentle yoga, or a nature walk. Avoid high-intensity training.".format(hrv["status"].lower()))

    if ds.get("body_battery_high") and ds["body_battery_high"] < 50:
        recommendations.append("🔋 *Body battery peaked at only {}*. Your body didn't recover overnight. Today: light movement only, nap if possible (20min before 2pm), prioritise sleep tonight.".format(ds["body_battery_high"]))

    # --- Stress ---
    if ds.get("avg_stress"):
        s = ds["avg_stress"]
        if s > 50:
            recommendations.append("😤 *High stress today* (avg {}). Immediate: 4-7-8 breathing (inhale 4s, hold 7s, exhale 8s). Today: walk 20min in nature, limit news/social media, schedule a worry window.".format(s))
        if len(stress_vals) >= 7 and mean(stress_vals[:7]) > 40:
            recommendations.append("😤 *Chronically elevated stress* (7d avg: {:.0f}). This suppresses immune function, impairs sleep, and promotes visceral fat storage. Systemic change needed: workload audit, boundaries, or regular meditation practice.".format(mean(stress_vals[:7])))

    # --- Activity ---
    if ds.get("total_steps"):
        steps = ds["total_steps"]
        goal = ds.get("daily_step_goal", 10000)
        if steps < goal * 0.5:
            recommendations.append("👣 *Steps well below goal* ({:,}/{:,}). Easiest wins: walk during calls, take stairs, 10-min post-meal walks (also improves blood sugar by 30%).".format(steps, goal))

    if act_7d == 0 and act_30d >= 4:
        recommendations.append("🏃 *No workouts this week*. Schedule one for tomorrow — even 20min is enough to maintain fitness. Consistency > intensity.")

    if len(mod_int_vals) >= 7 and len(vig_int_vals) >= 7:
        weekly_total_im = sum(mod_int_vals[:7] or [0]) + sum(vig_int_vals[:7] or [0]) * 2
        if weekly_total_im < 75:
            recommendations.append("⏱ *Intensity minutes very low* ({} this week). WHO minimum is 150 moderate/75 vigorous. Start with brisk 30-min walks 5x/week.".format(weekly_total_im))

    # --- Training Readiness ---
    if tm.get("training_readiness"):
        tr = tm["training_readiness"]
        if tr < 30:
            recommendations.append("✅ *Training readiness low* ({}). Your body needs recovery. Best options: gentle yoga, mobility work, sauna, or complete rest. Hard training today will dig a deeper recovery hole.".format(tr))
        elif tr > 70:
            recommendations.append("✅ *Training readiness high* ({})! Excellent day for a hard session — tempo run, heavy lifting, HIIT, or a long endurance effort. Your body can handle the load.".format(tr))
        elif 40 <= tr <= 55:
            recommendations.append("✅ *Training readiness moderate* ({}). Good for moderate effort — steady-state cardio, technique work, or moderate strength session. Avoid all-out efforts.".format(tr))

    # --- Hydration & Nutrition (inferred) ---
    if bc.get("weight") and ds.get("active_kcal"):
        w = bc["weight"]
        water_target = w * 0.033  # 33ml/kg baseline
        if ds["active_kcal"] > 300:
            water_target += 0.5  # extra for exercise
        recommendations.append(f"💧 *Hydration target*: ~{water_target:.1f}L today (based on {w:.0f}kg + activity). Dehydration impairs performance by 10-20% and raises RHR.")

    if activities and bc.get("weight"):
        w = bc["weight"]
        recommendations.append(f"🍗 *Post-workout nutrition*: Aim for {w*0.3:.0f}-{w*0.4:.0f}g protein within 2h of training. Today's total target: {w*1.8:.0f}-{w*2.2:.0f}g protein across meals.")

    # --- Lifestyle Pattern Recommendations ---
    if len(sleep_min_vals) >= 14:
        # Check sleep consistency (variance)
        sleep_std = stdev(sleep_min_vals[:14]) / 60 if len(sleep_min_vals) >= 14 else 0
        if sleep_std > 1.5:
            recommendations.append("🔄 *Sleep schedule inconsistent* (±{:.1f}h over 2 weeks). Irregular sleep disrupts circadian rhythm. Aim for the same bedtime ±30 min, even on weekends.".format(sleep_std))

    # Deduplicate
    seen = set()
    unique_recs = []
    for r in recommendations:
        key = r[:40]
        if key not in seen:
            seen.add(key)
            unique_recs.append(r)

    if unique_recs:
        sections.append("*━━━ 📋 RECOMMENDATIONS ━━━*\n" + "\n".join(unique_recs[:15]))
    else:
        sections.append("*━━━ 📋 RECOMMENDATIONS ━━━*\n✅ All metrics look solid today! Maintain current routine and stay consistent.")

    sections.append(f"_📊 {day_count} days of data • 7d/30d/90d analysis_")

    return "\n\n".join(sections)


# ═══════════════════════════════════════════════════════════════════════════════
#  TELEGRAM
# ═══════════════════════════════════════════════════════════════════════════════


def backfill(client: Garmin, con: sqlite3.Connection, days: int = 365):
    """Backfill last N days of data to bootstrap trend analysis."""
    backfill_naps(client, con)
    today = datetime.now()
    for i in range(days, 0, -1):
        d = (today - timedelta(days=i)).strftime("%Y-%m-%d")
        # Check if already fetched
        cur = con.cursor()
        cur.execute("SELECT 1 FROM daily_summary WHERE date = ?", (d,))
        if cur.fetchone():
            continue
        log.info("Backfilling %s ...", d)
        try:
            fetch_daily_summary(client, d, con)
            fetch_body_composition(client, d, con)
            fetch_sleep(client, d, con)
            fetch_activities(client, d, con)
            fetch_heart_rate(client, d, con)
            fetch_hrv(client, d, con)
            fetch_training_metrics(client, d, con)
            reconcile_daily_with_activities(con, d)
        except Exception as e:
            log.warning("Backfill error for %s: %s", d, e)


# ═══════════════════════════════════════════════════════════════════════════════
#  AI ANALYSIS (Claude)
# ═══════════════════════════════════════════════════════════════════════════════

def build_ai_context(con: sqlite3.Connection, today: str) -> str:
    """Build a comprehensive data dump for Claude to analyse."""
    cur = con.cursor()
    parts = []

    summary_date = _effective_summary_date(today)
    yesterday = (datetime.strptime(today, '%Y-%m-%d') - timedelta(days=1)).strftime('%Y-%m-%d')

    # Daily metrics use the 24h window date; sleep/HRV stay on today (last night)
    table_date_map = {
        "daily_summary": summary_date,
        "body_composition": summary_date,
        "sleep_data": today,
        "hrv_data": today,
        "training_metrics": summary_date,
    }
    for table, qdate in table_date_map.items():
        cur.execute(f"SELECT * FROM {table} WHERE date = ?", (qdate,))
        row = cur.fetchone()
        if row:
            cols = [d[0] for d in cur.description]
            data = {c: v for c, v in zip(cols, row) if v is not None}
            parts.append(f"=== {table.upper()} (date: {qdate}) ===\n{json.dumps(data, indent=2)}")

    # Activities — last 24h (yesterday + today)
    cur.execute("SELECT * FROM activities WHERE date IN (?, ?)", (today, yesterday))
    rows = cur.fetchall()
    if rows:
        cols = [d[0] for d in cur.description]
        acts = [{c: v for c, v in zip(cols, r) if v is not None} for r in rows]
        parts.append(f"=== ACTIVITIES (last 24h) ===\n{json.dumps(acts, indent=2)}")

    # Daytime naps — not part of SLEEP_DATA (that is the night only)
    naps = naps_for(con, (yesterday, today))
    if naps:
        parts.append("=== NAPS (daytime sleep, last 24h; NOT included in SLEEP_DATA totals) ===\n" + json.dumps(naps, indent=2))
    week_naps = naps_for(con, [(datetime.strptime(today, '%Y-%m-%d') - timedelta(days=i)).strftime('%Y-%m-%d') for i in range(7)])
    if week_naps:
        parts.append("=== NAPS (last 7 days) ===\n" + json.dumps(week_naps, indent=2))

    # 7-day history (compact)
    for table, key_cols in [
        ("daily_summary", ["date", "total_steps", "total_kcal", "active_kcal", "resting_hr", "avg_stress", "body_battery_high", "body_battery_low", "avg_spo2", "sedentary_s", "moderate_intensity_min", "vigorous_intensity_min"]),
        ("body_composition", ["date", "weight", "body_fat", "muscle_mass", "visceral_fat", "bmi"]),
        ("sleep_data", ["date", "total_sleep_min", "deep_sleep_min", "rem_sleep_min", "light_sleep_min", "awake_min", "sleep_score", "avg_hr_sleep"]),
        ("hrv_data", ["date", "last_night_avg", "weekly_avg", "status"]),
    ]:
        cols_str = ", ".join(key_cols)
        cur.execute(f"SELECT {cols_str} FROM {table} WHERE date <= ? ORDER BY date DESC LIMIT 7", (today,))
        rows = cur.fetchall()
        if rows:
            data = [{key_cols[i]: r[i] for i in range(len(key_cols)) if r[i] is not None} for r in rows]
            parts.append(f"=== {table.upper()} (last 7 days) ===\n{json.dumps(data, indent=2)}")

    # 30-day averages
    avgs = {}
    for table, col in [
        ("daily_summary", "total_steps"), ("daily_summary", "resting_hr"),
        ("daily_summary", "avg_stress"), ("daily_summary", "body_battery_high"),
        ("body_composition", "weight"), ("body_composition", "body_fat"),
        ("body_composition", "muscle_mass"), ("sleep_data", "total_sleep_min"),
        ("sleep_data", "deep_sleep_min"), ("sleep_data", "sleep_score"),
        ("hrv_data", "last_night_avg"),
    ]:
        cur.execute(f"SELECT AVG({col}) FROM {table} WHERE {col} IS NOT NULL AND date >= date(?, '-30 days')", (today,))
        r = cur.fetchone()
        if r and r[0]:
            avgs[f"{table}.{col}_30d_avg"] = round(r[0], 1)
    parts.append(f"=== 30-DAY AVERAGES ===\n{json.dumps(avgs, indent=2)}")

    # 90-day averages
    avgs90 = {}
    for table, col in [
        ("daily_summary", "total_steps"), ("daily_summary", "resting_hr"),
        ("body_composition", "weight"), ("body_composition", "body_fat"),
        ("body_composition", "muscle_mass"), ("sleep_data", "total_sleep_min"),
        ("sleep_data", "sleep_score"), ("hrv_data", "last_night_avg"),
    ]:
        cur.execute(f"SELECT AVG({col}) FROM {table} WHERE {col} IS NOT NULL AND date >= date(?, '-90 days')", (today,))
        r = cur.fetchone()
        if r and r[0]:
            avgs90[f"{table}.{col}_90d_avg"] = round(r[0], 1)
    parts.append(f"=== 90-DAY AVERAGES ===\n{json.dumps(avgs90, indent=2)}")

    # Activity frequency
    for period, days in [("7d", 7), ("30d", 30), ("90d", 90)]:
        cur.execute("SELECT COUNT(*) FROM activities WHERE date >= date(?, ?) AND date <= ?",
                    (today, f"-{days} days", today))
        cnt = cur.fetchone()[0]
        cur.execute("""SELECT type_key, COUNT(*) FROM activities
                       WHERE date >= date(?, ?) AND date <= ? AND type_key IS NOT NULL
                       GROUP BY type_key ORDER BY COUNT(*) DESC""",
                    (today, f"-{days} days", today))
        types = {r[0]: r[1] for r in cur.fetchall()}
        avgs[f"activities_{period}"] = {"total": cnt, "by_type": types}

    parts.append(f"=== ACTIVITY FREQUENCY ===\n{json.dumps(avgs, indent=2)}")

    # User notes
    cur.execute("SELECT note, added_at FROM user_notes ORDER BY added_at DESC")
    notes = cur.fetchall()
    if notes:
        notes_text = "\n".join(f"- [{n[1][:10]}] {n[0]}" for n in notes)
        parts.append(f"=== USER PERSONAL NOTES ===\n{notes_text}")

    # Previous AI reports (last 3) for continuity
    cur.execute("SELECT date, report FROM recommendations_log WHERE date < ? ORDER BY date DESC LIMIT 3", (today,))
    prev = cur.fetchall()
    if prev:
        prev_summaries = []
        for d, r in prev:
            # Extract just the AI section if it exists
            if "🤖 AI HEALTH ANALYSIS" in r:
                ai_part = r.split("🤖 AI HEALTH ANALYSIS")[1][:500]
                prev_summaries.append(f"[{d}]: {ai_part.strip()}")
        if prev_summaries:
            parts.append(f"=== PREVIOUS AI ANALYSES (for continuity) ===\n" + "\n---\n".join(prev_summaries))

    return "\n\n".join(parts)

