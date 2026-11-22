---
name: garmin
description: "The owner's Garmin health data (sleep, HRV, resting HR, Body Battery, stress, steps, weight and body composition, workouts, VO2max, training readiness) and his daily health report: 'how did I sleep', 'my HRV this week', 'am I recovered', 'what should I eat for lunch', 'my weight trend', 'set my health goal'."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] }
      }
  }
---

# garmin — the owner's health data

This is the owner's own Garmin bot, moved into you. The host syncs his Garmin Connect data every 30
minutes into a local store that keeps its history. You only read it: you never see his
Garmin login and cannot change anything in his Garmin account.

## Tools

```bash
python3 {baseDir}/garmin.py status                      # last sync, today at a glance, his goal and report days
python3 {baseDir}/garmin.py day [YYYY-MM-DD]            # every metric for a day
python3 {baseDir}/garmin.py history sleep_data.sleep_score --days 30   # a metric over time, stats, trend
python3 {baseDir}/garmin.py activities --days 14
python3 {baseDir}/garmin.py report [--all]              # the daily report (see below)
python3 {baseDir}/garmin.py context                     # all data the analyses are written from
python3 {baseDir}/garmin.py brief analysis|goal|food    # how to write each AI part
python3 {baseDir}/garmin.py save-report --text-file /tmp/report.md
python3 {baseDir}/garmin.py settings [--goal "…"] [--goal-days 2,4,6] [--ai-days 3,7] [--time 12:00]
python3 {baseDir}/garmin.py notes [add "…" | del ID]
```

Tables for `history`: daily_summary (total_steps, active_kcal, avg_stress, body_battery_*, …), sleep_data
(total_sleep_min, deep_sleep_min, rem_sleep_min, sleep_score, avg_spo2, …), heart_rate (resting_hr, …),
hrv_data (last_night_avg, weekly_avg, status, …), body_composition (weight, body_fat, muscle_mass, …),
training_metrics (vo2max_running, training_readiness, fitness_age). A wrong column name lists the real ones.

## Questions

Answer from the data, with the numbers: "how did I sleep" → `day` (sleep_data) and `history sleep_data.sleep_score
--days 14` for context. Data is from his watch; mid-day numbers (steps, calories) are partial — say so rather than
compare them with full days. If `status` says the last sync failed or is hours old, say the data may be stale.
Not medical advice: for anything that looks clinically worrying, say plainly he should see a doctor.

## The daily report (cron "Garmin daily report")

1. `report` (add `--all` when he asks for the full report now). Its first part is the rule-based report: send it
   as it is. It then says whether **AI analysis** and **goal coaching** are due today (his days), and if so gives
   the data context, his notes and the brief for each.
2. Write each due part yourself, following its brief exactly (tone: measured, numbers, no drama), and append it
   under its exact heading: `**🤖 AI HEALTH ANALYSIS**` / `**🎯 GOAL COACH**` (the next analyses find the earlier
   ones by these headings).
3. Save the whole text to a file and `save-report --text-file <file>` (the next analyses refer to earlier ones).
4. Deliver it with the `suslik-notify` skill: `--title "Health · <weekday> <d Mon>"`, `--body` the report,
   `--kind health`, `--dedupe garmin-report-<date>`, no `--target` (a tap opens a chat about it).

"What should I eat?" / the old Food button → `brief food` + `context`, then 3–5 specific dishes as the brief says.

## His settings, by his words

Goal, report time and days change only when he says so in chat ("my goal is 10 km under 50 min", "send the
health report at 9", "AI analysis every day"). Days are ISO numbers, 1 = Monday … 7 = Sunday. After changing
`--time`, also move the "Garmin daily report" cron job to that time (in the zone `garmin.py status` shows). Personal notes (allergies,
injuries, preferences) go in `notes add`; they shape the coaching and food suggestions.
