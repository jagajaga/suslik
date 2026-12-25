# SPDX-License-Identifier: AGPL-3.0-only
"""Mutants of circles' scheduled jobs and of an experimental instance's inputs: each breaks one rule of
scripts/circles-jobs.sh, scripts/experimental.py, scripts/desk-inputs.py, frontdesk/job_status.py, frontdesk/dirty.py,
frontdesk/daysign.py, frontdesk/genesis.py or scripts/trip-detect.sh in a copy of what their tests read, and the named tests must then fail at an
assertion of theirs. A crash or a time-out of the tests is no catch."""
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import mutant_scope
import pytest
from cpus import usable_cpus

ROOT = Path(__file__).resolve().parent.parent
J, I, G, D = ("test_circles_jobs.py::", "test_desk_inputs.py::", "test_frontdesk_genesis.py::", "test_frontdesk_daysign.py::")
SH, EX, DI, JS, DY = ("scripts/circles-jobs.sh", "scripts/experimental.py", "scripts/desk-inputs.py",
                      "frontdesk/job_status.py", "frontdesk/dirty.py")
LEFT = [J + f"test_a_leftover_is_gone_before_the_next_start_and_nothing_else_is_touched[{c}-it still runs]"
        for c in ("desk-dirty", "names", "horizon")]
STOPPED = [x.replace("it still runs", "it has stopped") for x in LEFT]
DIES = [J + f"test_a_client_that_dies_at_once_leaves_no_container_and_is_a_failure[{c}]" for c in ("desk-dirty", "names")]
MAY_BE = J + "test_with_a_leftover_that_may_still_be_there_nothing_is_started"
WAITED = I + "test_a_missing_calendar_is_waited_for_then_flags_every_day_until_it_is_back"
ACCOUNT = I + "test_a_missing_account_stops_the_copy_until_it_answers_or_the_owner_says_so"
CE = "scripts/calendar-export.py"
ADDR = "test_calendar_horizon.py::test_him_on_each_copy_is_found_by_his_addresses"
UPCOMING = "test_calendar_horizon.py::test_an_upcoming_record_names_him_by_address"
ALIAS = "test_calendar_horizon.py::test_his_send_as_aliases_are_his_addresses_too"
ADDRS = "test_calendar_horizon.py::test_the_horizon_knows_his_addresses_from_every_account_before_it_reads_an_event"
ROLES_EXPORTED = "test_calendar_horizon.py::test_the_upcoming_export_names_each_calendars_role_for_an_experimental_copy"
ROLES_COPIED = I + "test_the_main_exports_roles_decide_whose_each_calendar_is_and_an_older_export_flags"
ROLES_STRICT = I + "test_the_roles_are_read_strictly_and_an_unclear_one_is_left_out"
X = "test_experimental.py::"
TRIP_RUNS = X + "test_trip_detect_runs_once_and_says_what_it_found"
TRIP_OFF = [X + f"test_trip_detect_does_nothing_and_says_nothing_unless_the_owner_turned_it_on[{c}]"
            for c in ("never turned on", "turned off", "not 1")]
TRIP_SKIP = X + "test_trip_detect_skips_rather_than_risk_the_main_instance"
TRIP_ROOT = X + "test_trip_detect_refuses_where_docker_would_make_a_folder_as_root"
PARTS_RUNS = X + "test_parts_runs_contour_parts_once_and_says_how_many"
PARTS_SKIP = X + "test_parts_skips_rather_than_risk_the_main_instance"
PARTS_ROOT = X + "test_parts_refuses_where_docker_would_make_a_folder_as_root"

# (what breaks, file, text, replacement, the tests that must fail)
MUTANTS = [
    # ---- what a run leaves behind
    ("no look for a leftover before a start", SH, '''"$name" -aq)" || ! clear_left "$name"; then''',
     '''"$name" -aq)"; then''', LEFT),
    ("only a leftover that runs is found", SH, '''ids="$(mine "$1" -aq)" || return 1''',
     '''ids="$(mine "$1" -q)" || return 1''', STOPPED),
    ("another instance's containers are removed", SH,
     '''--filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"''', '''--filter "label=$LABEL=$1"''', LEFT),
    ("another job's containers are removed", SH, '''--filter "label=$LABEL=$1"
}''', '''--filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"
}''', LEFT),
    ("a missing project name asks docker for anybody's", SH,
     '''  [ -n "${COMPOSE_PROJECT_NAME:-}" ] || { echo "circles-jobs: COMPOSE_PROJECT_NAME is not set" >&2; return 1; }
''', "", [MAY_BE + "[no project name]"]),
    ("a start beside a container that cannot be removed", SH, '''so nothing is started"; return 1
  fi''', '''so nothing is started"
  fi''', [MAY_BE + "[it cannot be removed]", MAY_BE + "[docker does not answer]"]),
    ("what a run leaves stays", SH, '''  if ! clear_left "$name"; then echo''', '''  if false; then echo''',
     DIES + [J + "test_a_job_past_its_time_limit_is_ended_and_counts_as_failed"]),
    ("a container that goes on after its client counts as done", SH, "  case \"$rc\" in 0|4) return 1 ;; *)",
     "  case \"$rc\" in *)", [J + "test_a_client_that_ends_well_while_its_container_runs_is_no_success"]),
    ("the container carries no label of its job", SH, '''--label "$LABEL=$name" "$@"; rc=$?''',
     '''--label "$LABEL=any" "$@"; rc=$?''', DIES),
    ("no time limit", SH, '''limited() { timeout -k 30 "$RUN_S" "$@"; }''', '''limited() { "$@"; }''',
     [J + "test_a_job_past_its_time_limit_is_ended_and_counts_as_failed"]),
    # ---- when a job starts
    ("no lock", SH, "    flock -n 9 || exit 0\n", "", [J + "test_a_job_that_runs_is_not_started_twice_and_holds_up_no_other"]),
    ("one lock for every job", SH, '''9>"$C/jobs/.$name.lock"''', '''9>"$C/jobs/.lock"''',
     [J + "test_a_job_that_runs_is_not_started_twice_and_holds_up_no_other"]),
    ("the minute job starts on a stopped stack", SH, '''&& [ -z "$why" ]; then desk_runs || why="$DOWN"; fi''',
     '''&& [ -z "$why" ]; then :; fi''', [J + "test_a_minute_job_that_may_not_start_anything_starts_nothing[stopped]"]),
    ("the inputs start on a stopped stack", SH, '''[ -n "$why" ] || desk_runs || why="$DOWN"''', ":",
     [J + "test_a_minute_job_that_may_not_start_anything_starts_nothing[stopped]"]),
    ("an image may be pulled", SH, "--no-deps --pull never --label", "--no-deps --label",
     [J + "test_the_crontab_lines_start_only_circles_own_three_jobs"]),
    ("the container's path is taken for the host's", SH, 'C="$DATA_DIR/circles"', 'C="${SUSLIK_CIRCLES_DIR:-$DATA_DIR/circles}"',
     [J + "test_before_the_set_up_and_with_nothing_due_the_minute_job_looks_and_starts_nothing"]),
    ("the list of accounts is never mounted", SH, '''/calendar-settings.json"
''', '''/calendar-upcoming.jsonl"
''', [J + "test_the_list_of_accounts_is_mounted_from_beside_the_events"]),
    ("cron's line accepts whatever is missing", SH, "${CIRCLES_ACCEPT_CALENDARS:+--accept}",
     '$([ "$what" != calendar ] || echo --accept)', [J + "test_one_plain_command_accepts_a_calendar_removed_on_purpose"]),
    # ---- what shows
    ("the tick leaves no mark", SH, "    done_with desk-dirty 0 /dev/null || exit 1\n", "",
     [J + "test_before_the_set_up_and_with_nothing_due_the_minute_job_looks_and_starts_nothing"]),
    ("the same trouble fills the log", SH, '''  [ -n "$news" ] || return 0\n''', "", [J + "test_the_same_trouble_is_logged_once"]),
    ("a run that only waits fails the minute", SH, '''"$out" && case "$rc" in 0|4) ;;''', '''"$out" && case "$rc" in 0) ;;''',
     [J + "test_a_run_that_fails_or_only_waits_is_no_success"]),
    ("a run that only waits is a success", JS, '"ok_at": now if rc == 0 else', '"ok_at": now if rc in (0, WAITING) else',
     [J + "test_a_run_that_fails_or_only_waits_is_no_success"]),
    ("a job that stopped is never late", JS, "            behind = late is not None and (", "            behind = False and (",
     [J + "test_a_start_that_fails_shows_through_the_age_alone"]),
    ("a time still to come is a success", JS, "not -60_000 <= now_ms - int(r[\"ok_at\"])", "not now_ms - int(r[\"ok_at\"])",
     [J + "test_the_status_lines_name_every_trouble"]),
    ("a recent success hides a failure", JS, "state = FAILED if rc not in (0, SKIPPED, WAITING) else LATE", "state = LATE",
     [J + "test_a_run_that_fails_or_only_waits_is_no_success"]),
    ("a job that never ran is fine", JS, "r, state = {}, NEVER if due else IDLE", "r, state = {}, IDLE",
     [J + "test_a_start_that_fails_shows_through_the_age_alone"]),
    ("a traceback's words are shown", JS, ' if line.startswith(f"{job}: ")]', "]",
     [J + "test_a_run_that_fails_or_only_waits_is_no_success"]),
    ("a failure is forgotten with the next success", JS, 'now if failed else (before or {}).get("failed_at")', "now if failed else None",
     [J + "test_a_run_that_fails_or_only_waits_is_no_success"]),
    ("a missing calendar does not fail the doctor", JS, "all(fine(r) for r in got) and not lacks else 1", "all(fine(r) for r in got) else 1",
     [I + "test_what_is_missing_fails_the_doctor_and_reaches_no_app"]),
    # ---- the minute check
    ("the readers start before the set-up", DY, "    go = set_up(circles) and (due(", "    go = (due(",
     [J + "test_before_the_set_up_and_with_nothing_due_the_minute_job_looks_and_starts_nothing"]),
    ("a reader that waits for a signature starts every minute", DY, "0 <= now_ms - last[\"at\"] < WAIT_S * 1000:", "False:",
     [J + "test_after_a_restore_the_readers_look_every_ten_minutes_or_when_something_was_signed"]),
    ("a signature is seen only after the pause", DY, 'if last["heads"] == heads and 0', "if 0",
     [J + "test_after_a_restore_the_readers_look_every_ten_minutes_or_when_something_was_signed"]),
    # ---- the experimental instance's entry
    ("the jobs run where the front desk is off", EX,
     ' or "experimental-circles" not in get("COMPOSE_PROFILES").replace(",", " ").split():', ":",
     [J + "test_a_minute_job_that_may_not_start_anything_starts_nothing[profile off]"]),
    ("a folder linked into the main instance's is written", EX, "    if not problems and (not _inside(circles, data)",
     "    if False and (not _inside(circles, data)", [J + "test_settings_that_point_at_the_main_instance_are_refused"]),
    ("too little memory stops nothing", EX, '    if why:\n        env["CIRCLES_JOBS_SKIP"] = why\n', "",
     [J + "test_a_minute_job_that_may_not_start_anything_starts_nothing[too little memory]"]),
    ("a live call stops the jobs unasked", EX, 'if get("EXPERIMENTAL_CIRCLES_WAIT_FOR_CALL") == "on" and',
     'if get("EXPERIMENTAL_CIRCLES_WAIT_FOR_CALL") != "off" and', [J + "test_by_default_a_live_call_stops_nothing"]),
    ("a line counts on its log's folder", EX, 'mkdir -p {logs} && ', "", [J + "test_a_deleted_folder_stops_no_later_run"]),
    ("a path that cron would split is printed", EX, '        if not re.fullmatch(r"/[A-Za-z0-9._/-]+", p):', "        if False:",
     [J + "test_the_block_is_marked_and_each_line_stands_alone"]),
    ("every look is an acceptance", EX, "    if accept:\n", "    if True:\n",
     [J + "test_one_plain_command_accepts_a_calendar_removed_on_purpose"]),
    # ---- the main instance's calendar
    ("a missing account goes unseen", DI, "    if away:\n", "    if False:\n", [ACCOUNT]),
    ("an account with nothing in the events goes unseen", DI, 'away = sorted(set(last["accounts"]) - set(accounts))',
     'away = sorted({c["account"] for c in last["calendars"]} - set(accounts))',
     [I + "test_an_account_without_events_that_stops_answering_is_missed_too"]),
    ("a calendar that is gone is dropped at once", DI, "    if set(lost) - set(before) and", "    if False and", [WAITED]),
    ("the last copy is kept for ever", DI, ' and now_ms - last["at"] <= STALE_S * 1000:', ":", [WAITED]),
    ("a calendar already missing is waited for again", DI, "    if set(lost) - set(before) and", "    if lost and", [WAITED]),
    ("the copy does not say that a calendar is missing", DI, '    meta["missing"] = missing\n', "", [WAITED]),
    ("a missing calendar's known events are dropped", DI, "    return events + [e for evs in lost.values() for e in evs]",
     "    return events", [WAITED]),
    ("a missing calendar is forgotten with the next copy", DI, '"missing": meta["missing"]}', '"missing": []}',
     [WAITED]),
    ("the flag outlasts the last known event", DI, 'not in here and end_ms(e) > now_ms:', "not in here:",
     [I + "test_the_flag_ends_when_the_last_event_the_missing_calendar_had_is_over"]),
    ("files of two runs are put together", DI, "    if abs(at - events_mtime) > SAME_RUN_S:", "    if False:",
     [I + f"test_the_files_of_two_runs_are_not_put_together[{x} accounts]" for x in ("older", "newer")]),
    ("accounts read later than the events pass", DI, "    if abs(at - events_mtime) > SAME_RUN_S:",
     "    if events_mtime - at > SAME_RUN_S:", [I + "test_the_files_of_two_runs_are_not_put_together[newer accounts]"]),
    ("/dev/null is an empty calendar", DI, "            if not stat.S_ISREG(st.st_mode):", "            if False:",
     [I + "test_an_export_that_cannot_be_judged_is_refused[no setting]"]),
    ("an export no account answered is taken", DI, "    if not accounts:\n", "    if False:\n",
     [I + "test_an_export_that_cannot_be_judged_is_refused[no account]"]),
    ("what is compared with is written first", DI, '    write(out, "events.jsonl", ',
     '''    write(out, "last-copy.json", json.dumps({"at": meta["fetched_at"], "accounts": accounts, "events": events,
                                             "calendars": meta["calendars"], "missing": []}))
    write(out, "events.jsonl", ''', [I + "test_a_stop_in_the_middle_of_a_copy_forgets_no_missing_calendar[calendars.json]"]),
    ("since when is the last look", DI, '"since": since.get(c, now_ms)', '"since": now_ms',
     [I + "test_the_day_it_went_missing_is_kept_from_the_first_look"]),
    ("the first copy says nothing to compare", DI, '        said = (f"; ', '        said = "" and (f"; ',
     [I + "test_the_first_copy_says_what_to_compare_and_names_nothing"]),
    ("an all-day event ends with its day in UTC", DI, ".timestamp() + 12 * 3600) * 1000)", ".timestamp()) * 1000)",
     [I + "test_an_all_day_event_is_over_only_when_its_day_is_over_everywhere"]),
    # ---- the day signer
    ("a missing calendar flags nothing", "frontdesk/daysign.py",
     '    out["unclassified"] = out["unclassified"] or meta["incomplete"] ', "    pass ", [WAITED]),
    ("only one missing calendar counts", "frontdesk/daysign.py", 'for m in meta.get("missing") or [])',
     'for m in (meta.get("missing") or [])[1:])', [WAITED]),
    ("a missing calendar flags for ever", "frontdesk/daysign.py", 'any(int(m["until"]) > (now or 0) for m in', "any(True for m in",
     [I + "test_the_flag_ends_when_the_last_event_the_missing_calendar_had_is_over"]),
    ("the day the fetch ends in is signed", "frontdesk/daysign.py", "    return end.date() - dt.timedelta(days=1)",
     "    return end.date()", [D + "test_the_last_whole_day_across_a_clock_change", D + "test_a_run_signs_no_day_past_the_fetch_s_own_end"]),
    ("the fetch's end is read in UTC", "frontdesk/daysign.py", "    end = dt.datetime.fromtimestamp(covers_to / 1000, tz)",
     "    end = dt.datetime.fromtimestamp(covers_to / 1000, dt.timezone.utc)",
     [D + "test_the_table_ends_with_the_last_day_the_fetch_covers_whole", D + "test_the_last_whole_day_across_a_clock_change"]),
    ("the moment the fetch reaches is not used", "frontdesk/daysign.py", "    if covers_to:\n", "    if False:\n",
     [D + "test_the_table_ends_with_the_last_day_the_fetch_covers_whole"]),
    ("a run forgets the moment its fetch reaches", "frontdesk/daysign.py", 'meta.get("covers_to"), found, ',
     "None, found, ", [D + "test_a_run_signs_no_day_past_the_fetch_s_own_end"]),
    # ---- found trips: off until his app has "Not right?"
    ("trip-detect runs where he did not turn it on", "scripts/trip-detect.sh",
     '[ "${SUSLIK_TRIP_DETECT:-}" = 1 ] || exit 0\n', "",
     [J + f"test_trip_detect_runs_only_where_he_turned_it_on[{c}]" for c in ("by default", "turned off")]),
    ("trip-detect runs where circles is off", "scripts/trip-detect.sh", '[ -n "${SUSLIK_CIRCLES_DIR:-}" ] || exit 0\n', "",
     [J + "test_trip_detect_runs_only_where_he_turned_it_on[circles off]"]),
    # ---- starting over
    ("a reset leaves no log folders", "frontdesk/genesis.py", 'for c in (*P.CHAINS, "content", "names"):', "for c in ():",
     [G + "test_after_a_reset_every_reader_takes_the_new_logs_also_one_that_kept_running"]),
    ("a reset takes the folders from under who has them open", "frontdesk/genesis.py",
     "    os.unlink(os.path.join(anchor, RESETTING))\n",
     "    os.unlink(os.path.join(anchor, RESETTING))\n    os.rename(anchor, anchor + '.old')\n    os.mkdir(anchor)\n",
     [G + "test_after_a_reset_every_reader_takes_the_new_logs_also_one_that_kept_running"]),
    # ---- him on each copy, by his addresses (Google's self flags are about the calendar a copy is on)
    ("his answer is the calendar's self attendee's", CE,
     '                and str(a.get("email") or "").casefold() in mine), {})', "                and a.get(\"self\")), {})",
     [ADDR, UPCOMING]),
    ("the organizer is him by the calendar's flag", CE,
     '"organizer_me": str((ev.get("organizer") or {}).get("email") or "").casefold() in mine,',
     '"organizer_me": (ev.get("organizer") or {}).get("self") is True,', [ADDR]),
    ("the creator is never him", CE, '"creator_me": str((ev.get("creator") or {}).get("email") or "").casefold() in mine,',
     '"creator_me": False,', [ADDR]),
    ("an address is compared case by case", CE,
     '                and str(a.get("email") or "").casefold() in mine), {})',
     '                and str(a.get("email") or "") in mine), {})', [ADDR, UPCOMING]),
    ("his addresses come only from the accounts read before", CE,
     "        tzs[label] = account_timezone(tok)\n        listed.append((label, tok, cals))\n",
     "        tzs[label] = account_timezone(tok)\n        listed.append((label, tok, cals))\n"
     "        mine = frozenset(str(c.get('id')).casefold() for c in cals"
     " if c.get('primary') is True)\n        for cal in cals:\n            events += [horizon_record(label, cal['id'], e, "
     "mine) for e in upcoming_events(tok, cal['id'], days, now)]\n        listed.pop()\n", [ADDRS]),
    # ---- whose each calendar is, on an experimental instance: the main export names it, desk-inputs copies it
    ("the main export names no calendar's role", CE, "                roles.append(calendar_role(label, name, cal))\n",
     "", [ROLES_EXPORTED]),
    ("the main export names no address", CE,
     '    addresses.update({label: c["id"] for label, _, cals in listed', '    addresses.update({} and {label: c["id"] for label, _, cals in listed',
     [ROLES_EXPORTED]),
    ("the copy reads no roles", DI, "int(mtime * 1000), *roles_of(settings))", "int(mtime * 1000))", [ROLES_COPIED]),
    ("an older export's calendar is his", DI,
     '            role = roles.get(cal_id) or {"access_role": "", "primary": False, "data_owner": ""}',
     '            role = roles.get(cal_id) or {"access_role": "owner", "primary": True, "data_owner": ""}',
     [ROLES_COPIED]),
    ("the account's address is not copied", DI,
     '                cals[cal_id]["account_address"] = addresses[r.get("account", "")]', "                pass",
     [ROLES_COPIED, ROLES_EXPORTED]),
    ("a malformed role is taken", DI, ' and isinstance(role["primary"], bool)', "", [ROLES_STRICT]),
    ("the upcoming export names him by no address", CE, "    rec.update(him_by_address(ev, mine))\n", "",
     [UPCOMING]),
    ("his aliases are not his", CE, "    out.update(a for _, tok, _ in listed for a in send_as(tok))\n", "", [ALIAS]),
    ("an alias Gmail would not give stops the export", CE, "    except (RuntimeError, OSError, ValueError):\n        return []",
     "    except ValueError:\n        return []", [ALIAS]),
    ("the copy drops his address fields", DI,
     '            **{k: r[k] for k in ("organizer_me", "creator_me") if isinstance(r.get(k), bool)},\n', "",
     [ROLES_COPIED]),
    # ---- trip-detect on an experimental instance
    ("trip-detect runs without the owner's yes", EX, ' or get("SUSLIK_TRIP_DETECT") != "1" or not front_desk_on():',
     " or not front_desk_on():", TRIP_OFF),
    ("trip-detect runs during a live call", EX,
     '    if live_call(get("EXPERIMENTAL_OF_PROJECT")):\n        log("trip-detect skipped: a live call',
     '    if False:\n        log("trip-detect skipped: a live call', [TRIP_SKIP + "[live call]"]),
    ("trip-detect reads a graph that is not checked", EX,
     'if not graph_nodes() or not wait_healthy("graph-tools", 1):', "if not graph_nodes():",
     [TRIP_SKIP + "[graph not checked]"]),
    ("trip-detect's disk is not looked at", EX, "why = disk_problem(free_here, TRIP_DISK,",
     "why = None and disk_problem(free_here, TRIP_DISK,", [TRIP_SKIP + "[disk]"]),
    ("trip-detect's memory is not looked at", EX, "why = memory_problem(mem_available(f.read()), mem_bytes(TRIP_MEMORY),",
     "why = None and memory_problem(mem_available(f.read()), mem_bytes(TRIP_MEMORY),", [TRIP_SKIP + "[memory]"]),
    ("trip-detect writes a folder of someone else's", EX,
     "        if not os.path.isdir(d) or os.stat(d).st_uid != uid:", "        if not os.path.isdir(d):",
     [TRIP_ROOT + "[someone else's folders]"]),
    ("trip-detect leaves a missing folder to Docker", EX,
     "        if not os.path.isdir(d) or os.stat(d).st_uid != uid:",
     "        if os.path.isdir(d) and os.stat(d).st_uid != uid:",
     [TRIP_ROOT + "[no trips-found]", TRIP_ROOT + "[no graph-subcap]"]),
    ("trip-detect's settings are not checked", EX, '            log(f"trip-detect refused: {p}")\n        return 1',
     '            log(f"trip-detect refused: {p}")\n        return 0', [TRIP_ROOT + "[settings]"]),
    ("a failed trip-detect counts as done", EX,
     '        log(f"trip-detect failed (exit {r.returncode}); see docker logs of the run")\n        return 1',
     '        log(f"trip-detect failed (exit {r.returncode}); see docker logs of the run")\n        return 0',
     [X + "test_trip_detect_dry_run_and_a_failed_run"]),
    ("trip-detect's result is not said", EX, "    log(f\"trip-detect: {result[-1][7:] if result else 'done'}\")",
     "    log(\"trip-detect: done\")", [TRIP_RUNS]),
    # the automatic parts (scripts/experimental.py parts)
    ("the parts read a graph that is not checked", EX, 'if not (graph_nodes() and wait_healthy("graph-tools", 1)):',
     "if not graph_nodes():", [PARTS_SKIP + "[graph not checked]"]),
    ("the parts write a folder of someone else's", EX,
     "        if not (os.path.isdir(d) and os.stat(d).st_uid == uid):", "        if not os.path.isdir(d):",
     [PARTS_ROOT + "[someone else's folders]"]),
    ("the parts run during a live call", EX,
     '    if live_call(get("EXPERIMENTAL_OF_PROJECT")):\n        log(f"{what} skipped: a live call',
     '    if False:\n        log(f"{what} skipped: a live call', [PARTS_SKIP + "[live call]"]),
    ("the parts' memory is not looked at", EX, "why = memory_problem(mem_available(f.read()), mem_bytes(PARTS_MEMORY),",
     "why = None and memory_problem(mem_available(f.read()), mem_bytes(PARTS_MEMORY),", [PARTS_SKIP + "[memory]"]),
    ("a failed parts run counts as done", EX,
     "        log(f\"{what} failed (exit {r.returncode}): {why[-1] if why else 'it said nothing more'}\")\n        return 1",
     "        log(f\"{what} failed (exit {r.returncode}): {why[-1] if why else 'it said nothing more'}\")\n        return 0",
     [X + "test_a_failed_parts_run_is_a_failure"]),
    ("the crontab has no parts line", EX, 'DAILY = {"parts": "20 3 * * *", ', "DAILY = {",
     [J + "test_the_block_is_marked_and_each_line_stands_alone"]),
    ("the crontab has no trip-detect line", EX, "for cmd, when in {**CRON, **DAILY}.items()]",
     "for cmd, when in CRON.items()]", [J + "test_the_block_is_marked_and_each_line_stands_alone"]),
    ("two calendars of one name keep a role", DI, "    return ({k: v for k, v in roles.items() if k not in twice},",
     "    return (roles,", [ROLES_STRICT]),
]
TREES = ("config", "scripts", "frontdesk")
COPIED = ("scripts/circles-jobs.sh", "scripts/experimental.py", "scripts/desk-inputs.py", "frontdesk/job_status.py",
          "frontdesk/dirty.py", "frontdesk/daysign.py", "frontdesk/genesis.py", "scripts/trip-detect.sh",
          "scripts/calendar-export.py")  # what a
# mutant changes
OWN = re.compile(r"^E\s+(AssertionError|assert |Failed: DID NOT RAISE)", re.M)
LIMIT_S = 240
CHUNK = 8
CHUNKS = [MUTANTS[i:i + CHUNK] for i in range(0, len(MUTANTS), CHUNK)]


def copy_tree(dest: Path) -> None:
    """The checkout as the tests read it: what a mutant changes and the tests are copies, the rest is linked."""
    dest.mkdir()
    for p in ROOT.iterdir():
        if p.name in TREES:
            shutil.copytree(p, dest / p.name, ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
        elif p.name not in ("tests", ".git", "data", "pytest.ini"):
            (dest / p.name).symlink_to(p)
    (dest / "tests").mkdir()
    for p in (ROOT / "tests").glob("*.py"):
        if p.name != "conftest.py" and "mutant" not in p.name:
            shutil.copy(p, dest / "tests" / p.name)
    (dest / "pytest.ini").write_text("[pytest]\n", encoding="ascii")


def run_copy(dest: Path, nodes: list, first: bool = True) -> tuple:
    """(exit code or "time", output)"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.update(PYTHONPATH=str(dest / "frontdesk"), PYTHONDONTWRITEBYTECODE="1",
               PEOPLE_REGISTRY_CODE=str(ROOT / "openclaw" / "skills" / "people-registry"))
    args = [sys.executable, "-m", "pytest", "-q", *(["-x"] if first else []), "-p", "no:cacheprovider", "--rootdir", str(dest),
            "-c", str(dest / "pytest.ini"), "--basetemp", str(dest / "tmp"), *[str(dest / "tests" / n) for n in nodes]]
    try:
        r = subprocess.run(args, cwd=dest, env=env, capture_output=True, text=True, timeout=LIMIT_S)
    except subprocess.TimeoutExpired as e:
        return "time", str(e.stdout)[-2000:]
    return r.returncode, r.stdout + r.stderr


def workers() -> int:
    return min(8, usable_cpus())


def verdict(dest: Path, mutant) -> str:
    """"" when a test of those named failed at an assertion of its own, else what happened."""
    _, file, text, repl, nodes = mutant
    copy_tree(dest)
    path = dest / file
    src = path.read_text(encoding="utf-8")
    if src.count(text) != 1:
        return f"its text is in {file} {src.count(text)} times"
    path.write_text(src.replace(text, repl), encoding="utf-8")
    code, out = run_copy(dest, nodes)
    shutil.rmtree(dest, ignore_errors=True)
    if code == 0:
        return "survived"
    return "" if code == 1 and OWN.search(out) else f"no assertion failed (exit {code}): {out[-1500:]}"


def test_each_mutant_has_its_own_name_and_the_list_of_files_is_whole():
    assert len({m[0] for m in MUTANTS}) == len(MUTANTS) and {m[1] for m in MUTANTS} == set(COPIED)


@pytest.mark.parametrize("part", range(4))
def test_every_named_test_passes_unbroken(tmp_path, part):
    nodes = sorted({n for m in MUTANTS for n in m[4]})[part::4]
    copy_tree(tmp_path / "c")
    code, out = run_copy(tmp_path / "c", nodes, first=False)
    m = re.search(r"(\d+) passed", out)
    assert code == 0 and int(m.group(1)) >= len(nodes), out[-3000:]


@pytest.mark.parametrize("chunk", range(len(CHUNKS)))
def test_mutants_are_caught(tmp_path, chunk):
    # the gate: only those its change can reach (tests/mutant_scope.py); the nightly run takes every one
    mutants = [m for m in CHUNKS[chunk] if mutant_scope.wanted(__file__, m[1], m[4])]
    if not mutants:
        pytest.skip("the change reaches none of this chunk's mutants")
    with ThreadPoolExecutor(max_workers=min(workers(), len(mutants))) as ex:
        got = list(ex.map(lambda im: verdict(tmp_path / f"m{im[0]}", im[1]), enumerate(mutants)))
    bad = [f"{m[0]}: {why}" for m, why in zip(mutants, got) if why]
    assert not bad, "not caught:\n" + "\n\n".join(bad)
