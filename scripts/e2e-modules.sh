# SPDX-License-Identifier: AGPL-3.0-only
# shellcheck shell=bash
# Module checks of the from-scratch install test. Sourced by scripts/e2e-install-test.sh, which
# provides: say ok bad check inside sh_in sched run_job calls IN NAME MOCK OWNER_ID.
#
# Each module gets synthetic data shaped like what its real source leaves behind
# (tests/e2e/seed_modules.py) and is then run the way the installation runs it: its own job,
# inside the scheduler container, through the socket proxy. Nothing here has a real account;
# what that leaves unproven is said in each module's page under docs/modules/.

VAULT=/srv/mybot/vault
DATA=/srv/mybot/data
JOBLOGS=$DATA/home/.local/state/suslik/scheduler/logs

# sent "needle" [needle...]: how many messages to the owner hold every needle.
sent() { calls | python3 -c '
import json, sys
calls = json.load(sys.stdin)
texts = [str(c["params"].get("text", "")) for c in calls
         if c["kind"] == "telegram" and c["method"] == "sendMessage" and str(c["params"].get("chat_id")) == sys.argv[1]]
print(sum(all(n in t for n in sys.argv[2:]) for t in texts))' "$OWNER_ID" "$@"; }
# owner_texts N: the owner's messages after the first N, to say what was sent when nothing should be.
owner_texts() { calls | python3 -c '
import json, sys
calls = json.load(sys.stdin)
texts = [str(c["params"].get("text", "")) for c in calls
         if c["kind"] == "telegram" and c["method"] == "sendMessage" and str(c["params"].get("chat_id")) == sys.argv[1]]
for t in texts[int(sys.argv[2]):]:
    print("        sent: " + t[:300].replace("\n", " / "))' "$OWNER_ID" "$1"; }
llm_asked() { calls | python3 -c '
import json, sys
print(sum(c["kind"] == "llm" and c["method"] == "messages" and sys.argv[1] in c["params"].get("system", "") for c in json.load(sys.stdin)))' "$1"; }
# job_at ISO JOB: run a job with the proactive jobs' clock set (they send inside time windows).
# The running scheduler also starts these jobs on the real clock; while one of its runs holds the
# job, --once answers busy, so try again (as run_job does).
job_at() { once "docker exec -e PROACTIVE_NOW=$1 mybot-scheduler-1 python3 stack/scheduler/scheduler.py --once $2"; }
seed() { sh_in "python3 tests/e2e/seed_modules.py $* && chown -R 1000:1000 $IN $VAULT $DATA"; }
add_module() { if sh_in "./install module add $1" >/dev/null 2>&1; then ok "module add $1"; else bad "module add $1"; fi; }
# setting KEY VALUE: change one line of config/instance.env the way the installer does.
setting() { sh_in "python3 -c \"import sys; sys.path.insert(0, 'scripts'); import installer; installer.set_settings({'$1': '$2'})\""; }
doctor() { if sh_in "./install doctor $1"; then ok "doctor $1${2:+ ($2)}"; else bad "doctor $1"; fi; }

modules_people_proactive() {
  local today before; today="$(inside date -u +%F)"; before="$(sent)"

  say "== 11. modules: people and proactive on an installation with nothing imported =="
  add_module people
  add_module proactive
  local seen=0
  # the scheduler re-reads its jobs once a minute; on a loaded CI box allow three rounds (about 3 minutes)
  for _ in $(seq 1 40); do inside docker logs mybot-scheduler-1 2>&1 | grep -q 'jobs changed: +.*proactive-brief' && { seen=1; break; }; sleep 5; done
  [ "$seen" = 1 ] && ok "the running scheduler picked up the new modules' jobs without a restart" || bad "the scheduler did not notice the new modules"
  for job in people-digest people-notes proactive-brief proactive-promises proactive-nudges; do
    if run_job "$job"; then ok "job $job succeeds with no source at all"; else bad "job $job on an empty installation"; fi
  done
  # Today's window, before the calendar has anything: what the scheduler's own run does when CI
  # happens to run in the morning. The day must still get its brief once the meeting arrives (13).
  if job_at "${today}T08:35:00" proactive-brief; then ok "the brief's send window on an empty day: nothing to say, no failure"; else bad "brief in its send window on an empty day"; fi
  check "the meeting digest finds no meetings and stops cleanly" sched "bash -c 'cd proactive && python3 digest.py'"
  if [ "$(sent)" = "$before" ]; then ok "nothing was sent to the owner about nothing"; else
    bad "a message was sent from an empty installation"; owner_texts "$before"; fi

  say "== 12. modules: people from a synthetic roster and contacts =="
  seed "people --root $IN --vault $VAULT --today $today"
  if run_job people-digest; then ok "job people-digest"; else bad "job people-digest"; fi
  [ "$(sent 'Same person?' 'Jordan Rivera (Contacts' 'Jordan Rivera (Telegram)')" = 1 ] \
    && ok "the roster and the contacts were seeded and one \"same person?\" question reached the owner's chat" \
    || bad "no \"same person?\" question for the two records of one name"
  run_job people-digest >/dev/null 2>&1 || true
  [ "$(sent 'Same person?')" = 1 ] && ok "the question is not asked twice" || bad "the same question was sent again"
  if run_job people-notes; then ok "job people-notes"; else bad "job people-notes"; fi
  check "People notes were written for the owner and the person they talk to" \
    sh_in "[ -s '$VAULT/People/Alex Example.md' ] && grep -q '^person_id: p_' '$VAULT/People/Jordan Rivera.md' && grep -q '200000002' '$VAULT/People/Jordan Rivera.md'"
  check "the note links the person's Telegram chat and counts its messages" \
    sh_in "grep -q 'Telegram/Jordan_Rivera/Jordan_Rivera|Telegram chat]] · 3 messages' '$VAULT/People/Jordan Rivera.md'"
  doctor people

  say "== 13. modules: proactive from a synthetic calendar, a recorded meeting and a chat =="
  seed "proactive --root $IN --vault $VAULT --meetings $DATA/meeting-sync --today $today"
  if run_job proactive-promises; then ok "job proactive-promises"; else bad "job proactive-promises"; fi
  check "a promise was found in the chat by the model stand-in and stored" sh_in "tail -5 $JOBLOGS/proactive-promises.log | grep -q '\"new\": 1'"
  [ "$(llm_asked 'explicit commitments')" -ge 1 ] && ok "the chat excerpt went to the configured model endpoint" || bad "the model endpoint was not asked"
  if job_at "${today}T09:05:00" proactive-brief; then ok "job proactive-brief in its send window, after an empty run earlier that morning"; else bad "job proactive-brief"; fi
  [ "$(sent 'Route planning' 'Jordan Rivera' 'E2E-LINE' 'Dana Whitfield (not in your people yet)')" = 1 ] \
    && ok "the brief reached the owner: the meeting, the known guest with the model's line, the unknown guest" \
    || bad "the brief did not arrive as expected"
  job_at "${today}T09:20:00" proactive-brief || true
  local briefs; briefs="$(sent 'Route planning')"
  [ "$briefs" = 1 ] && ok "the brief is sent once a day" || bad "the brief was sent $briefs times, not once"
  if run_job proactive-nudges; then ok "job proactive-nudges"; else bad "job proactive-nudges"; fi
  check "the meeting digest renders the recorded meeting (dry run)" \
    sched "bash -c 'cd proactive && python3 digest.py --dry-run --jobs e2e-meeting-1 --out-dir $DATA/e2e-out && grep -q \"Take the 60 m rope\" $DATA/e2e-out/digest-e2e-meeting-1.txt'"
  run_job people-notes >/dev/null 2>&1 || true
  check "the contact met in the calendar got a note of their own (the two records stay apart until the owner answers)" \
    sh_in "grep -q 'jordan.rivera@example.org' '$VAULT/People/Jordan Rivera (2).md'"
  doctor proactive
}

modules_states() {
  say "== 15. the installer says what is proven and what is not =="
  local list; list="$(sh_in './install module list' 2>/dev/null | tr -s ' ')"
  for row in 'people yes proven' 'proactive yes proven' 'backup - proven' 'telegram - experimental' 'whatsapp - experimental' 'meetings - experimental'; do
    if grep -q "^$row " <<<"$list"; then ok "module list: $row"; else bad "module list does not say: $row"; fi
  done
  check "each experimental module names the part that needs a real account" \
    sh_in "./install module list | grep -c -e 'experimental: the sign-in and the export from Telegram need a real account' -e 'experimental: the download from Google Drive needs a real backup' | grep -qx 2"
}

modules_timeline() {
  say "== 14. Maps Timeline import from a synthetic export (both formats) =="
  seed "timeline --data $DATA"
  for script in maps_timeline maps_days maps_tracks; do
    check "scripts/$script.py runs in the scheduler container" sched "python3 scripts/$script.py"
  done
  check "places, countries and the flight are in the notes" \
    sh_in "grep -q 'Clock Tower Cafe' '$VAULT/Maps/Timeline/Location History.md' && grep -q 'Germany' '$VAULT/Maps/Timeline/Location History.md' && grep -q '940 km' $VAULT/Maps/Timeline/Flights.md"
  check "per-day data for both formats, with a track from each raw source" sh_in "python3 - <<'PY'
import json
old = json.load(open('$VAULT/Maps/Timeline/data/2021.json'))['days']
new = json.load(open('$VAULT/Maps/Timeline/data/2025.json'))['days']
assert old['2021-03-02']['source'] == 'old' and len(old['2021-03-02']['track']) >= 2, old
assert new['2025-06-10']['source'] == 'timeline1' and len(new['2025-06-10']['track']) >= 2, new
PY"
}

# cypher QUERY: run a statement in the installation's Memgraph (its own password, never printed);
# CSV out, quotes removed.
cypher() { sh_in "docker exec mybot-memgraph-1 sh -c 'printf \"%s;\\n\" \"\$0\" | mgconsole --username \"\$MEMGRAPH_USER\" --password \"\$MEMGRAPH_PASSWORD\" --output-format=csv' \"$1\" | tr -d '\"'"; }
# backup_status EXPR: a Python expression over the backup's status file (st) must be true.
backup_status() { sh_in "python3 - <<'PY'
import json, sys
st = json.load(open('$DATA/home/.local/state/suslik/backup-status.json'))
t = st.get('last_restore_test') or {}
sys.exit(0 if ($1) else 1)
PY"; }

modules_backup() {
  say "== 23. modules: backup (restic over rclone to a directory, online Memgraph snapshot, restore test through the proxy) =="
  setting BACKUP_REMOTE "$DATA/backups/repo"
  add_module backup
  sleep 70      # one scheduler tick, so it has seen the new module
  check "switching the module on started no backup (the first run is the scheduled one)" \
    inside sh -c "[ ! -e $JOBLOGS/bot-backup.log ] && docker logs mybot-scheduler-1 2>&1 | grep -q 'jobs changed: +.*bot-backup'"
  local started; started="$(inside docker inspect --format '{{.State.StartedAt}}' mybot-memgraph-1)"
  check "the repository exists and its password is a private file" \
    sh_in "[ \"\$(stat -c '%a %u' $DATA/backups/config/restic-password)\" = '600 1000' ] && [ -d $DATA/backups/repo/restic/data ]"
  cypher "CREATE (a:Entity {name: 'E2E-GRAPH-ALPHA', group_id: 'main'})-[:RELATES_TO {fact: 'E2E-GRAPH-FACT'}]->(b:Entity {name: 'E2E-GRAPH-BETA', group_id: 'main'}), (:Episodic {name: 'e2e-episode'})-[:MENTIONS]->(a)" >/dev/null \
    && ok "a small graph: 2 entities, 1 fact, 1 episode" || bad "could not write the synthetic graph"
  if sched "python3 stack/scheduler/scheduler.py --once bot-backup" >/dev/null 2>&1; then ok "job bot-backup succeeds in the scheduler"; else bad "job bot-backup"; sh_in "tail -30 $JOBLOGS/bot-backup.log" || true; fi
  check "status: backup ok with a fresh graph snapshot taken online (no downtime)" \
    backup_status "st['last_backup_result'] == 'ok' and st['last_backup_stats']['graph_downtime_s'] == 0 and st['last_backup_stats']['memgraph_snapshot_bytes'] > 0"
  check "restore test: the snapshot booted in a throwaway Memgraph has the live counts (2 entities, 1 fact, 1 episode)" \
    backup_status "st['last_restore_result'] == 'ok' and not t['problems'] and t['restored_counts'] == st['last_backup_stats']['graph_counts'] and (t['restored_counts']['entities'], t['restored_counts']['facts'], t['restored_counts']['episodes']) == (2, 1, 1)"
  check "restore test: SQLite online copies pass integrity_check, every staged file matches its checksum" \
    backup_status "t['sqlite_checked'] >= 1 and t['files_checksummed'] >= t['sqlite_checked'] + 1"
  # the copies leave staging once restic holds them (#122); the kept manifest names each, and the restore test
  # above restored and checksummed every file it lists
  check "the people registry is among the SQLite copies the snapshot holds" sh_in "python3 - <<'PY'
import json, sys
m = json.load(open('$DATA/backups/staging/manifest.json'))
sys.exit(0 if any(k.endswith('people-registry__people.db') and 'sqlite/' + k in m['sha256'] for k in m['sqlite']) else 1)
PY"
  check "the SQLite copies are not kept on the data disk after the upload" sh_in "[ ! -e $DATA/backups/staging/sqlite ]"
  [ "$(cypher 'MATCH (n:Entity) RETURN count(n)' | tail -1)" = 2 ] && ok "the live graph still has its data" || bad "the live graph after the backup"
  [ "$(inside docker inspect --format '{{.State.StartedAt}}' mybot-memgraph-1)" = "$started" ] \
    && ok "the live graph was never stopped or restarted" || bad "the backup restarted the live graph"
  check "what is stored is ciphertext (no vault text, no graph name, no secret name)" \
    sh_in "! grep -rIlq -e 'E2E-GRAPH-ALPHA' -e 'Jordan Rivera' -e 'TELEGRAM_BOT_TOKEN' $DATA/backups/repo"
  check "the throwaway Memgraph and the restore scratch are gone" \
    inside sh -c "! docker ps -a --format '{{.Names}}' | grep -q restore-test && [ ! -e $DATA/backups/restore-test ]"
  local first; first="$(sh_in "python3 -c \"import json; print(json.load(open('$DATA/home/.local/state/suslik/backup-status.json'))['last_restore_test']['sqlite_checked'])\"")"
  cypher "CREATE (:Entity {name: 'E2E-GRAPH-GAMMA', group_id: 'main'})" >/dev/null
  if sched "python3 stack/scheduler/scheduler.py --once bot-backup" >/dev/null 2>&1; then ok "a second night's run succeeds"; else bad "second bot-backup run"; fi
  check "second run: the new snapshot replaced the old one (3 entities restored) and the staging area was not scanned into itself" \
    backup_status "st['last_restore_result'] == 'ok' and t['restored_counts']['entities'] == 3 and t['sqlite_checked'] == $first"
  check "two snapshots, readable with the repository password" \
    sched "bash -c 'python3 scripts/backup.py restic snapshots --json | python3 -c \"import json,sys; sys.exit(0 if len(json.load(sys.stdin)) == 2 else 1)\"'"
  # a run killed mid-way (the scheduler container restarted): the recover job records it as failed
  sh_in "python3 - <<'PY'
import json, os, time
p = '$DATA/home/.local/state/suslik/backup-status.json'
st = json.load(open(p))
st['running_since'] = time.time() - 600
json.dump(st, open(p, 'w'))
os.chown(p, 1000, 1000)
PY"
  if run_job backup-recover; then ok "job backup-recover"; else bad "job backup-recover"; fi
  check "a killed run is recorded as failed, not left running" \
    backup_status "'running_since' not in st and st['last_backup_result'] == 'failed' and 'interrupted' in st['last_backup_error']"
  if sched "python3 stack/scheduler/scheduler.py --once bot-backup" >/dev/null 2>&1; then ok "the next run succeeds again"; else bad "bot-backup after a killed run"; fi
  doctor backup "it says the directory target is on this machine's own disk"
}

# media_ok NOTE NAME ORIGINAL: the note's signed link for NAME, fetched through the auth proxy
# with the panel login, returns exactly the ORIGINAL file.
media_ok() { sh_in "u=\$(sed -n 's/^user: //p' state/auth/initial-password.txt); p=\$(sed -n 's/^password: //p' state/auth/initial-password.txt); url=\$(grep -o 'http://127.0.0.1:8080/secure/media/[^)\"]*$2[^)\"]*' '$1' | head -1); [ -n \"\$url\" ] && curl -fsS -u \"\$u:\$p\" \"\$url\" | cmp -s - '$3'"; }
media_denied() { sh_in "u=\$(sed -n 's/^user: //p' state/auth/initial-password.txt); p=\$(sed -n 's/^password: //p' state/auth/initial-password.txt); url=\$(grep -o 'http://127.0.0.1:8080/secure/media/[^)\"?]*$2' '$1' | head -1); [ -n \"\$url\" ] && [ \"\$(curl -s -o /dev/null -w '%{http_code}' -u \"\$u:\$p\" \"\$url?t=AAAA\")\" = 404 ]"; }

modules_telegram() {
  local today tg=$DATA/telegram-backup note=$VAULT/Telegram/Jordan_Rivera/Jordan_Rivera.md
  today="$(inside date -u +%F)"
  say "== 24. modules: telegram history (render, encrypted media and vault from a synthetic export; no account) =="
  add_module telegram
  # Section 12 wrote a stand-in chat note at this path by hand. The backup never replaces a note it cannot
  # prove it wrote (scripts/owned_notes.py), so that one would stay: remove it, this run renders its own.
  sh_in "rm -f '$note'"
  seed "telegram --home $tg --today $today"
  sh_in "cp $tg/data/media/*/*e2e-photo.png $DATA/e2e-photo.png"
  check "the pipeline's own check: not signed in, media to the encrypted store, links through the proxy" \
    sh_in "scripts/stack run --rm -T telegram-backup bash bin/daily.sh --check --online | tr -s ' ' | grep -c -e 'signed in: no' -e 'media: mediacrypt:Telegram/media, links through the decrypting proxy' | grep -qx 2"
  if sched "scripts/telegram-backup.sh --no-export" >/dev/null 2>&1; then ok "the daily pipeline without the export step runs in its container, started by the scheduler"; else bad "telegram daily pipeline (--no-export)"; sh_in "tail -20 $tg/logs/daily-*.log" || true; fi
  if sh_in "grep -q 'E2E-TG-HELLO' '$note' && grep -q '· Alex Example\*\*' '$note' && grep -q '^chat_id: 200000002' '$note' && grep -q '> Telegram · private · 3 messages' '$note'" >/dev/null 2>&1; then
    ok "the chat is a note in the vault, the owner's messages signed with the owner's name"
  else
    bad "the chat is a note in the vault, the owner's messages signed with the owner's name"
    # what the run did and what it left, for the person reading the run (synthetic data only)
    sh_in "tail -40 $tg/logs/daily-*.log; find $VAULT/Telegram $tg/vault -maxdepth 3 | head -20; head -15 '$note'" || true
  fi
  check "the photo is served through its signed link, byte for byte" media_ok "$note" e2e-photo.png "$DATA/e2e-photo.png"
  check "a wrong signature gets the same 404 as a missing file" media_denied "$note" e2e-photo.png
  check "the store holds ciphertext under encrypted names; nothing but notes in the vault; the staging copy is gone" \
    sh_in "[ -n \"\$(find $DATA/media/store -type f)\" ] && [ -z \"\$(find $DATA/media/store -name '*e2e-photo*')\" ] && ! grep -rqa 'IHDR' $DATA/media/store && [ -z \"\$(find $VAULT/Telegram -type f ! -name '*.md')\" ] && [ -z \"\$(find $tg/data/media $tg/data/media-stage -type f 2>/dev/null)\" ]"
  if sched "python3 stack/scheduler/scheduler.py --once telegram-backup" >/dev/null 2>&1; then bad "the real job reported success without a Telegram session"; else ok "the real job fails without a session instead of pretending (needs a real account)"; fi
  check "its log says why" sh_in "grep -q 'could not fetch chat list' $tg/logs/backup-*.log"
  check "the failed run still rendered, and the photo already in the store kept its link" media_ok "$note" e2e-photo.png "$DATA/e2e-photo.png"
  # doctor exits 1 here (that is the point); read its output, not its status (pipefail)
  if grep -q 'install module login telegram' <<<"$(sh_in "./install doctor telegram" 2>&1 || true)"; then ok "doctor telegram says the sign-in is missing"; else bad "doctor telegram did not point at the sign-in"; fi
}

modules_whatsapp() {
  local today n=15550100199 wa=$DATA/whatsapp note=$VAULT/WhatsApp/Jordan_Rivera/Jordan_Rivera.md key
  today="$(inside date -u +%F)"
  say "== 25. modules: whatsapp (a synthetic crypt15 backup; no Google account) =="
  setting WHATSAPP_BACKUP_EMAIL backup@example.org
  setting WHATSAPP_NUMBERS "$n"
  add_module whatsapp
  key="$(inside sh -c 'head -c 32 /dev/urandom | od -An -tx1 | tr -d " \n"')"
  if sh_in "printf '%s\n' '$key' | ./install secret WHATSAPP_DECRYPTION_KEY" >/dev/null 2>&1; then ok "the 64-character key through ./install secret"; else bad "./install secret WHATSAPP_DECRYPTION_KEY"; fi
  check "the key is in the importer's own secrets file and in no other service's" \
    sh_in "grep -q '^WHATSAPP_DECRYPTION_KEY=' state/secrets/whatsapp.env && [ \"\$(grep -l WHATSAPP state/secrets/*.env)\" = state/secrets/whatsapp.env ] && [ \"\$(stat -c %a state/secrets/whatsapp.env)\" = 600 ]"
  seed "whatsapp --wa $wa --number $n --today $today"
  if sh_in "scripts/stack run --rm -T whatsapp-importer bash /wa/e2e-plain/encrypt.sh $n" >/dev/null 2>&1; then ok "a backup encrypted with that key, laid out as the Drive download leaves it (full database, one daily increment, contacts, media)"; else bad "could not build the synthetic crypt15 backup"; fi
  check "what is on disk before the import is ciphertext" sh_in "ls $wa/backups/$n/Databases/msgstore.db.crypt15 $wa/backups/$n/Databases/msgstore-increment-1.db.crypt15 >/dev/null && ! grep -rqa 'E2E-WA-' $wa/backups/$n/Databases $wa/backups/$n/Backups"
  if sh_in "docker exec -e WHATSAPP_SKIP_DOWNLOAD=1 mybot-scheduler-1 python3 stack/scheduler/scheduler.py --once whatsapp-import" >/dev/null 2>&1; then ok "job whatsapp-import from the decrypt stage on (importer and uploader started by the scheduler through the proxy)"; else bad "job whatsapp-import"; sh_in "tail -30 $wa/daily-*.log" || true; fi
  check "decrypted with the key: the full database's message and the contact's name are in the vault" \
    sh_in "grep -q 'E2E-WA-FULL hello from the full database' '$note' && grep -q '· Jordan Rivera\*\*' '$note' && grep -q '· Alex Example\*\*' '$note'"
  check "the daily increment was merged: its text and its photo follow the full database's messages" \
    sh_in "grep -q 'E2E-WA-INCREMENT from the daily delta' '$note' && grep -q '> WhatsApp · private · 4 messages' '$note' && grep -q 'applied .*msgstore-increment-1.db' $wa/daily-*.log"
  check "the full database's photo is served through its signed link, byte for byte" media_ok "$note" IMG-E2E-0001.jpg "$wa/backups/$n/Media/WhatsApp Images/IMG-E2E-0001.jpg"
  check "so is the increment's photo, found by its hash" media_ok "$note" IMG-E2E-0002.jpg "$wa/backups/$n/Media/WhatsApp Images/IMG-E2E-0002.jpg"
  check "media is ciphertext in the store and absent from the vault; the graph sidecar was written" \
    sh_in "! grep -rqa 'E2E-WA-PHOTO' $DATA/media/store && [ -z \"\$(find $DATA/media/store -name 'IMG-E2E*')\" ] && [ -z \"\$(find $VAULT/WhatsApp -type f ! -name '*.md')\" ] && [ \"\$(wc -l < $wa/whatsapp-messages.jsonl)\" = 5 ]"
  local before; before="$(sh_in "sha256sum '$note'")"
  sh_in "docker exec -e WHATSAPP_SKIP_DOWNLOAD=1 mybot-scheduler-1 python3 stack/scheduler/scheduler.py --once whatsapp-import" >/dev/null 2>&1 \
    && [ "$before" = "$(sh_in "sha256sum '$note'")" ] && ok "a second run changes nothing" || bad "second whatsapp-import run"
  if sched "python3 stack/scheduler/scheduler.py --once whatsapp-import" >/dev/null 2>&1; then bad "the real job reported success without a Google sign-in"; else ok "the real job (with the download) fails without a Google sign-in instead of pretending (needs a real backup)"; fi
  check "its log says what is missing" sh_in "grep -q 'no master token' $wa/daily-*.log"
  # doctor exits 1 here (that is the point); read its output, not its status (pipefail)
  if grep -q 'install module login whatsapp' <<<"$(sh_in "./install doctor whatsapp" 2>&1 || true)"; then ok "doctor whatsapp says the Google sign-in is missing"; else bad "doctor whatsapp did not point at the sign-in"; fi
}

# cx METHOD PATH [JSON]: the connector service's answer, asked from inside its own container with its bearer (the way the
# Suslik server asks it). Prints the JSON; never the bearer.
cx() { sh_in "docker exec -i mybot-suslik-connect-1 python3 -c '
import json, os, sys, urllib.request
sys.path.insert(0, \"scripts\")
import connector
tok = open(connector.token_file()).read().strip()
body = sys.argv[3].encode() if len(sys.argv) > 3 else None
req = urllib.request.Request(\"http://127.0.0.1:8001\" + sys.argv[2], data=body, method=sys.argv[1],
                             headers={\"authorization\": \"Bearer \" + tok, \"content-type\": \"application/json\"})
try:
    print(urllib.request.urlopen(req, timeout=180).read().decode())
except urllib.error.HTTPError as e:
    print(e.read().decode()); sys.exit(1)
' $1 '$2' ${3:+'$3'}"; }

modules_addons() {
  local pid digest got run note
  say "== 16. add-ons: a chat message becomes a Slack backup in the vault (the model stub, a fake Slack) =="
  setting SLACK_API_ROOT "http://$NET.1:8099/slack/api"
  setting EXEC_MODE full                       # the stub's exec call runs without a person to approve it in Telegram
  add_module suslik
  for _ in $(seq 1 60); do sh_in "scripts/stack ps --format '{{.Service}} {{.Health}}' | grep -qx 'suslik-connect healthy'" && break; sleep 5; done
  check "the connector service is up" sh_in "scripts/stack ps --format '{{.Service}} {{.Health}}' | grep -qx 'suslik-connect healthy'"
  # what Connections ▸ Slack leaves behind for a linked workspace, and the folder the assistant writes the add-on in
  sh_in "d=$DATA/home/.local/state/suslik/slack && mkdir -p \$d && printf 'xoxp-e2e-fake-token\n' > \$d/demo.token && chmod 600 \$d/demo.token && chown -R 1000:1000 \$d"
  sh_in "docker exec mybot-openclaw-gateway-1 rm -rf /tmp/e2e-addon-slack && docker cp connectors/examples/addons/slack-backup mybot-openclaw-gateway-1:/tmp/e2e-addon-slack && docker exec -u 0 mybot-openclaw-gateway-1 chown -R node /tmp/e2e-addon-slack" >/dev/null

  # the owner asks in chat; the model (stub) answers with the skill's command, the assistant runs it
  inside curl -fsS -X POST -H 'Content-Type: application/json' \
    -d "{\"from_id\": $OWNER_ID, \"text\": \"Please back up all the text in my Slack every day\"}" "$MOCK/_inject" >/dev/null
  pid=""
  for _ in $(seq 1 60); do
    pid="$(cx GET /v1/connectors 2>/dev/null | python3 -c 'import json,sys; print(next((p["id"] for p in json.load(sys.stdin).get("proposals", []) if p.get("kind") == "addon"), ""))' 2>/dev/null || true)"
    [ -n "$pid" ] && break; sleep 5
  done
  if [ -n "$pid" ]; then ok "a chat message made an add-on proposal (the assistant ran the add-ons skill)"; else
    bad "no proposal came from the chat message"
    calls | python3 -c 'import json,sys; [print("        llm:", c["params"]) for c in json.load(sys.stdin) if c["kind"] == "llm"][-3:]' || true
    # go on with the same skill run by hand, so the rest of the path is still checked
    sh_in "docker exec mybot-openclaw-gateway-1 python3 /home/node/.openclaw/skills/addons/addons.py propose --dir /tmp/e2e-addon-slack --chat agent:main:main" || true
    pid="$(cx GET /v1/connectors | python3 -c 'import json,sys; print(next((p["id"] for p in json.load(sys.stdin).get("proposals", []) if p.get("kind") == "addon"), ""))')"
  fi
  check "the owner's Inbox got the approval item (the server's log names a new security item)" \
    sh_in "docker logs mybot-suslik-gateway-1 2>&1 | grep -q 'inbox: new .* kind=security .*with target'"

  # the proof: its own tests and a trial on the samples, in a real sandbox with no network
  got=""
  for _ in $(seq 1 60); do
    got="$(cx GET "/v1/connectors/proposals/$pid" | python3 -c 'import json,sys; p=(json.load(sys.stdin).get("addon") or {}).get("proof") or {}; print(p.get("state",""), (p.get("tests") or {}).get("passed",0), (p.get("dryRun") or {}).get("count",0))')"
    case "$got" in checking*|"") sleep 5 ;; *) break ;; esac
  done
  [ "${got%% *}" = passed ] && ok "its tests and the trial passed in the sandbox ($got)" || bad "proof: $got"
  digest="$(cx GET "/v1/connectors/proposals/$pid" | python3 -c 'import json,sys; print(json.load(sys.stdin)["digest"])')"
  # approval: the connector's route that the signed connector.approve ends in (the device signature is the apps' tests')
  if cx POST "/v1/connectors/$pid/approve" "{\"digest\": \"$digest\"}" >/dev/null; then ok "approved"; else bad "approve"; fi
  run=""
  for _ in $(seq 1 60); do
    run="$(sh_in "cat $DATA/home/.local/state/suslik/connectors/my-slack-backup/addon-run.json 2>/dev/null" || true)"
    [ -n "$run" ] && break; sleep 5
  done
  local day before; day="$(inside date -u -d @$(( $(inside date -u +%s) - 86400 )) +%F)"; before="$(inside date -u -d @$(( $(inside date -u +%s) - 172800 )) +%F)"
  note="$VAULT/Add-ons/Slack/Demo Team/general/$day.md"
  check "the first run wrote one note per channel per day into Add-ons/Slack" \
    sh_in "grep -q '\*\*$day 09:15 · Alex Example\*\*' '$note' && test -f '$VAULT/Add-ons/Slack/Demo Team/boats/$before.md'"
  echo "$run" | grep -q 'Saved 4 Slack messages from 3 channels' && ok "its row says what it did: Saved 4 Slack messages from 3 channels." \
    || bad "first run: $(echo "$run" | head -c 300)"
  check "the reader called Slack's read methods only" sh_in "curl -fsS $MOCK/_calls | python3 -c '
import json,sys
m={c[\"method\"] for c in json.load(sys.stdin) if c[\"kind\"]==\"slack\"}
sys.exit(0 if m and m <= {\"auth.test\",\"conversations.list\",\"conversations.history\",\"conversations.replies\",\"users.info\"} else 1)'"
  check "the add-on's code never had the Slack token (not in its folder, its inputs or its notes)" \
    sh_in "! grep -rq 'xoxp-e2e-fake-token' $DATA/home/.local/state/suslik/connectors/my-slack-backup $VAULT/Add-ons"
  cx GET /v1/connectors | python3 -c '
import json,sys
row=next(c for c in json.load(sys.stdin)["connectors"] if c["id"]=="my-slack-backup")
a=row["addon"]; assert a["lastRun"]["ok"] and a["nextRun"] and a["schedule"]=="Every day at 03:00", a
print("        row:", row["state"], "|", row["detail"], "| next", a["nextRun"])' && ok "the row shows what it did, its last and its next run" || bad "the row has no add-on block"

  # incremental: one more message, one more run, only that day's note changes
  inside curl -fsS -X POST -H 'Content-Type: application/json' -d '{"channel": "C1", "text": "One more thing."}' "$MOCK/_slack" >/dev/null
  if sched "python3 scripts/connectors_run.py run my-slack-backup" >/dev/null; then ok "a second run"; else bad "second run"; fi
  check "the second run added the new message to that day's note" sh_in "grep -q 'One more thing.' '$note'"
  check "and said so: one channel" sh_in "grep -q 'from 1 channel' $DATA/home/.local/state/suslik/connectors/my-slack-backup/addon-run.json"

  # paused: nothing runs, and it is still listed
  cx PUT /v1/connectors/my-slack-backup '{"on": false}' >/dev/null && ok "paused" || bad "pause"
  check "a paused add-on is not run by the scheduler's tick" sh_in "docker exec mybot-scheduler-1 python3 scripts/connectors_run.py tick | grep -qv 'my-slack-backup: ok'"
}
