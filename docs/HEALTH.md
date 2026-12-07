# Health monitor

The `health-monitor` job (`scripts/healthcheck.py`, every 30 minutes) messages you on
Telegram through `scripts/notify-telegram.sh`, and only when something **changes**:

- A problem must show up on **2 consecutive runs** before it alerts, so a blip inside one
  30-minute window stays quiet. Critical problems alert on the first run.
- While a problem stays broken it re-alerts **at most once a day**.
- When an alerted problem clears, one **"✅ Recovered"** line is sent.
- **Quiet hours 22:00–09:00** (in `OWNER_TZ`) hold everything except critical problems. Held
  alerts and recovery notes go out on the first run after 09:00.
- Every **Monday at 09:15** (`health-summary`) one message arrives: "all systems OK" or the
  list of current issues, plus backup and disk figures, plus one `⬆️ Updates:` line when
  internet-facing software is behind upstream. If that message does not arrive, the monitor
  itself is broken.
- If the monitor crashes, the scheduler reports the failed job to you directly
  (`on_failure = "notify"` in `config/jobs.toml`).

State: `health-state.json` in the state directory
(`<data>/home/.local/state/suslik/` on a default install).

Checks that belong to a module (`fresh:telegram`, `fresh:gmail`, `backup:*`, ...) run only
when the module is in `MODULES`.

## Checks

| Key | What | Severity |
|---|---|---|
| `unit:<job>` | the job's last run failed or hit its time limit (`<state>/scheduler/logs/<job>.log`) | warn |
| `stale:<job>` | the job has not started within its limit: 1 h for people-notes and openclaw-watch, 3 h for calendar-export and vault-snapshot, 14 h for link-people, otherwise 26 h or twice its own interval | warn |
| `scheduler:down` | the scheduler's heartbeat is older than 10 min. Only visible to a monitor run started by hand, since the scheduler starts the monitor; the container's own health check and restart policy are the first line, the Monday summary the dead-man switch | **critical** |
| `container:<name>` | missing, not running, unhealthy or restart-looping. The expected set is what `scripts/stack config --services` lists for the modules in `MODULES`, plus `HEALTH_EXTERNAL_CONTAINERS`. The graph database expected is `memgraph` | warn |
| `mcp:<name>` | the graph tool servers do not answer a real graph-backed MCP call (`scripts/mcp-probe.py`) | warn |
| `memgraph:memory` | Memgraph's resident memory is above 85% of its own `--memory-limit` (past it, queries fail): raise `MEMGRAPH_MEMORY_LIMIT_MB` / `MEMGRAPH_MEM_LIMIT` | warn |
| `fresh:telegram`, `telegram:incomplete`, `telegram:fatal` | the newest Telegram backup log is older than 26 h, finished without `DAILY RUN DONE`, or logged `FATAL` | warn |
| `telegram:signed_out` | Telegram signed the backup out of the account (`config/signed-out.json`, written by the run that saw it; a new sign-in removes it) | warn |
| `fresh:whatsapp` | the newest WhatsApp message is older than 72 h. Usually the phone's Google Drive backup stopped | warn |
| `fresh:calendar` | the calendar export is older than 3 h | warn |
| `fresh:gmail` | no finished Gmail import in 26 h | warn |
| `fresh:graph` | the newest graph episode is older than 48 h | warn |
| `fresh:meetings`, `meetings:failed`, `meetings:stuck` | the meetings feeder did not finish in 26 h, failed, or ingested nothing because every note is "too recent" | warn |
| `maps-graph:unprocessed`, `maps-graph:failed` | a Google Maps Timeline export sent to the assistant (bot inbound media or `DATA_DIR/maps-takeout/inbox`) is not merged and in the graph 6 h after it arrived, or the last `maps-graph-incremental.sh` run failed. No age limit: location data is as new as the owner's last phone export | warn |
| `link-people:failed` | the last `link-people` run exited non-zero | warn |
| `backup:age` | the last good backup is older than 26 h or the last run failed (warn). **Critical** after 2 failed nights or 50 h without a good backup, and when no backup has ever succeeded | warn / **critical** |
| `backup:restore` | the restore test failed, or no good restore test in 26 h | warn |
| `backup:graph`, `backup:mirror`, `backup:copy:<id>`, `backup:copies`, `backup:stuck` | the graph dump was skipped (writers busy), the mirror (`BACKUP_MIRROR`) failed, a copy that is on was not made (docs/modules/backup.md "Copies of your backup"), the list of copies could not be read, the backup has been running for more than 8 h | warn |
| `disk:<mount>` | `/` or the data volume at 92 % or more (warn; `HEALTH_DISK_WARN_PCT`), **95 % or more (critical)** | warn / **critical** |
| `memory` | less than 1.5 GB of memory available | warn |
| `gtoken:<label>` | a Google refresh token expired. `check-google-tokens.py` already messages you on its own, so this appears only in `--list` and the weekly summary | summary only |
| `meeting-sync:healthz` | the meeting-sync service's `/healthz` is not 200 (module `meetings`) | warn |
| `bootstrap:<file>`, `bootstrap:total` | one of the assistant's bootstrap files (`openclaw/workspace/AGENTS.md`, `…/MEMORY.md`, `…/USER.md`, …) is above 95 % of the limit OpenClaw cuts it at (`agents.defaults.bootstrapMaxChars`: AGENTS above 38,000 characters of 40,000; USER has its own 4,000), or all of them above 95 % of `bootstrapTotalMaxChars`. **Critical** once over the limit: the assistant no longer sees the end of the file. The nightly `bootstrap-budget` job (`scripts/bootstrap_budget.py`) keeps them at 80 % by moving sections into skills | warn / **critical** |
| `bootstrap:budget-job` | the nightly split failed its no-loss checks and restored the files (warn), or only pinned sections are left to move (summary only) | warn / summary only |
| `check:<name>` | a check crashed (a bug in the monitor should be visible too) | warn |
| `update:security:<component>` | a published advisory affects a running internet-facing version, or OS security updates are off or stuck for more than 3 days (from `scripts/update-check.py`). Low-severity advisories are summary-only | warn / summary only |
| `update:stale` | the update check has not refreshed its status in 3 days | warn |
| `patches:drift` | the checkout is not a public commit plus its declared changes: a tracked file edited, a local commit, or an untracked file no change declares (`scripts/patches.py check`; docs/UPDATES.md "Your own changes") | critical |
| `patches:waiting` | a declared change does not fit the next release (it conflicts, or its tests fail there): the update waits until the owner chooses in Settings ▸ Updates | warn |
| `addon:<id>` | one of your add-ons that is on failed its last run (with its reason), or has not run for twice its interval (26 h for a daily one, two weeks for a weekly one) | warn |
| `selfadmin:stuck`, `selfadmin:locked` | a self-administration request has waited more than 5 min unread (the service is not running); it is locked (summary only). Only when `SELFADMIN=on` ([SELF_ADMIN.md](SELF_ADMIN.md)) | warn / summary only |

## Silencing

```bash
docker exec <project>-scheduler-1 python3 scripts/healthcheck.py --list      # current problems and their keys
docker exec <project>-scheduler-1 python3 scripts/healthcheck.py --silence fresh:whatsapp --days 14
docker exec <project>-scheduler-1 python3 scripts/healthcheck.py --unsilence fresh:whatsapp
```

A silenced problem does not alert until the silence expires. It still shows in the weekly
summary, marked "(silenced)".

Thresholds are constants at the top of `scripts/healthcheck.py`. Tests:
`tests/test_healthcheck.py`. How jobs are run and reported:
[PACKAGING.md §8](PACKAGING.md#8-jobs-one-manifest).
