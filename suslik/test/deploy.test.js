// SPDX-License-Identifier: AGPL-3.0-only

// deploy/deploy.sh takes every deployment-specific value from deploy/.env (or SUSLIK_DEPLOY_ENV) and the
// environment, and refuses to touch docker while one is missing: a half-configured deploy must not start. It deploys
// the gateway and the meetings service as one compose project.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const SCRIPT = path.join(ROOT, 'deploy', 'deploy.sh');
const EXAMPLE = path.join(ROOT, 'deploy', '.env.example');
const TOKEN = 'upload-token-0123456789abcdef';

// What deploy.sh and the fakes need. Only these and the fakes are on its PATH.
const TOOLS = ['cat', 'chmod', 'cut', 'dirname', 'grep', 'mktemp', 'rm', 'sed', 'seq', 'sleep', 'tail'];
const system = (name) => {
  const found = ['/usr/bin', '/bin'].map((d) => path.join(d, name)).find((f) => fs.existsSync(f));
  assert.ok(found, `${name} is needed to run deploy.sh`);
  return found;
};
const FAKES = ['docker', 'docker-compose'];

/** Each fake must be a regular, executable file that answers as a fake, or the script is not started. */
function checkFakes (bin) {
  for (const name of FAKES) {
    const file = path.join(bin, name);
    assert.ok(fs.lstatSync(file).isFile(), `${name} is a regular file`);
    fs.accessSync(file, fs.constants.X_OK);
    const r = spawnSync(file, ['--fake'], { encoding: 'utf8', env: { PATH: bin } });
    assert.equal(r.stdout, `fake ${name}\n`, `the fake ${name} runs`);
  }
}

/**
 * Runs deploy.sh with a fake `docker` that logs its arguments and succeeds (healthz answers at once), except:
 * a `run` mounting a path containing "/missing" fails (no such host folder), `ps` prints `holders`, and what the
 * token write gets on stdin is kept apart. The meetings env file is a readable local file unless `env` names another.
 * With `plugin: false` the fake has no `compose` command, and a fake standalone `docker-compose` logs as "docker-compose …".
 * Live calls: `live` lists what each `suslik-admin live status` prints in turn (the last one repeats; none: no gateway
 * container runs), `fallback` what the old image's database query prints.
 * Its PATH, home and temporary files are this call's own folder. `broken` names a fake that cannot run, and
 * `unchecked` starts the script anyway: together they show that no other command takes its place.
 */
function deploy (env, { holders = '', meetingsEnv = `UPLOAD_TOKEN=${TOKEN}\n`, plugin = true, live = null, fallback = '', args = [], broken = '', unchecked = false } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-deploy-'));
  const log = path.join(dir, 'docker.log');
  const stdin = path.join(dir, 'token.stdin');
  fs.writeFileSync(path.join(dir, 'meetings.env'), meetingsEnv);
  fs.writeFileSync(path.join(dir, 'live'), (live || []).join('\n') + '\n');
  fs.writeFileSync(path.join(dir, 'fallback'), fallback);
  const bin = path.join(dir, 'bin');
  fs.mkdirSync(bin);
  for (const name of TOOLS) fs.symlinkSync(system(name), path.join(bin, name));
  fs.writeFileSync(path.join(bin, 'docker'), `#!/bin/sh
[ "$1" = --fake ] && { echo 'fake docker'; exit 0; }
echo "$*" >> '${log}'
case "$*" in
  ps\\ --filter\\ name=^suslik-gateway\\$*) ${live ? 'echo suslik-gateway' : ':'} ;;
  exec\\ suslik-gateway\\ suslik-admin\\ live\\ status*)
    n=$(cat '${dir}/n' 2>/dev/null || echo 0); n=$((n + 1)); echo $n > '${dir}/n'
    line=$(sed -n "\${n}p" '${dir}/live'); [ -n "$line" ] || line=$(grep . '${dir}/live' | tail -n 1)
    printf '%s\\n' "$line"; exit 0 ;;
  exec\\ suslik-gateway\\ node\\ -e*) cat '${dir}/fallback'; exit 0 ;;
  compose\\ *) ${plugin ? 'exit 0' : 'exit 1'} ;;
  *src=*/missing*) exit 1 ;;
  ps\\ *) printf '%s' '${holders}'; [ -n '${holders}' ] && echo ;;
  *meetings.token*) cat > '${stdin}' ;;
  run\\ --rm\\ -i\\ *) cat > /dev/null ;;
esac
exit 0
`, { mode: 0o755 });
  fs.writeFileSync(path.join(bin, 'docker-compose'), `#!/bin/sh
[ "$1" = --fake ] && { echo 'fake docker-compose'; exit 0; }
echo "docker-compose $*" >> '${log}'
exit 0
`, { mode: 0o755 });
  if (broken) fs.chmodSync(path.join(bin, broken), 0o644);
  const own = { PATH: bin, HOME: dir, TMPDIR: dir };
  for (const key of [...Object.keys(own), 'BASH_ENV', 'GH_TOKEN']) assert.ok(!(key in env), `a test does not set ${key}`);
  assert.ok(env.SUSLIK_DEPLOY_ENV, 'never the real deploy/.env');
  const all = { SUSLIK_MEETINGS_ENV_FILE: path.join(dir, 'meetings.env'), SUSLIK_DEPLOY_LIVE_POLL_SECONDS: '0', ...env, ...own };
  assert.ok(!all.SUSLIK_MEETINGS_ENV_FILE || all.SUSLIK_MEETINGS_ENV_FILE.startsWith(os.tmpdir() + path.sep), 'only a test file');
  if (!unchecked) checkFakes(bin);
  const r = spawnSync(system('bash'), ['--noprofile', '--norc', SCRIPT, ...args], { encoding: 'utf8', env: all });
  if (!unchecked) checkFakes(bin);
  return { ...r, calls: fs.existsSync(log) ? fs.readFileSync(log, 'utf8').trim().split('\n') : [],
    token: fs.existsSync(stdin) ? fs.readFileSync(stdin, 'utf8') : null };
}

const settings = () => Object.fromEntries(fs.readFileSync(EXAMPLE, 'utf8').split('\n')
  .filter((l) => /^[A-Z_]+=/.test(l)).map((l) => [l.slice(0, l.indexOf('=')), l.slice(l.indexOf('=') + 1)]));
const script = () => fs.readFileSync(SCRIPT, 'utf8');
const listed = (name) => new Set(script().match(new RegExp(`${name}=\\(([^)]*)\\)`))[1].split(/\s+/).filter(Boolean));
const folderChecks = (calls) => calls.filter((c) => c.endsWith(' alpine:3 test -d /d')).length;
const composeUp = (calls) => calls.some((c) => /^compose -p suslik-gateway -f deploy\/docker-compose\.yml up -d --remove-orphans$/.test(c));

for (const name of FAKES) {
  test(`a fake ${name} that cannot run stops the test, and no other command is used`, () => {
    const others = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-deploy-others-'));
    const ran = path.join(others, 'ran');
    for (const other of [...FAKES, 'curl', 'git', 'gh']) {
      fs.writeFileSync(path.join(others, other), `#!/bin/sh\necho ${other} >> '${ran}'\n`, { mode: 0o755 });
    }
    const env = { SUSLIK_DEPLOY_ENV: EXAMPLE };
    const options = { broken: name, plugin: name !== 'docker-compose' };
    for (const other of [...FAKES, 'curl', 'git', 'gh']) {
      spawnSync(path.join(others, other), [], { env: {} });
      assert.equal(fs.readFileSync(ran, 'utf8'), `${other}\n`, 'a marker records that it ran');
      fs.rmSync(ran);
    }
    const before = process.env.PATH;
    process.env.PATH = `${others}:${before}`;
    try {
      assert.throws(() => deploy(env, options), { code: 'EACCES' });
      const r = deploy(env, { ...options, unchecked: true });
      if (name === 'docker') {
        assert.equal(r.status, 1, r.stderr);
        assert.deepEqual(r.calls, []);
        assert.equal(r.stderr.match(/is not an existing directory/g).length, listed('MEETINGS_DIRS').size);
        assert.match(r.stderr, /nothing was changed/);
      } else {
        assert.equal(r.status, 126, r.stderr);
        assert.match(r.stderr, /docker-compose: Permission denied/);
        assert.ok(r.calls.includes('compose version'));
      }
      assert.ok(!r.calls.some((c) => / up -d /.test(c)));
    } finally {
      process.env.PATH = before;
    }
    assert.ok(!fs.existsSync(ran), 'no other command ran');
  });
}

test('a missing setting stops the deploy before docker runs, naming what is missing', () => {
  const r = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE, SUSLIK_TELEGRAM_CHAT_ID: '' });
  assert.notEqual(r.status, 0);
  assert.match(r.stderr, /missing settings: SUSLIK_TELEGRAM_CHAT_ID\b/);
  assert.deepEqual(r.calls, [], 'docker never called');
});

test('with no settings file every required setting is reported', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-deploy-env-'));
  const r = deploy({ SUSLIK_DEPLOY_ENV: path.join(dir, 'absent.env') });
  assert.notEqual(r.status, 0);
  assert.deepEqual(r.calls, []);
  fs.writeFileSync(path.join(dir, 'empty.env'), '# nothing\n');
  const r2 = deploy({ SUSLIK_DEPLOY_ENV: path.join(dir, 'empty.env'), SUSLIK_MEETINGS_ENV_FILE: '' });
  assert.notEqual(r2.status, 0);
  const dirs = listed('MEETINGS_DIRS');
  for (const key of Object.keys(settings())) {
    if (key !== 'SUSLIK_BASE_PATH' && !dirs.has(key)) assert.match(r2.stderr, new RegExp(`\\b${key}\\b`), key);
  }
  assert.deepEqual(r2.calls, []);
});

test('the settings file is read as data, the environment wins, and both services deploy', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-deploy-env-'));
  const file = path.join(dir, 'deploy.env');
  fs.writeFileSync(file, fs.readFileSync(EXAMPLE, 'utf8') + `SUSLIK_HOME="/srv/from-file"\nX=$(touch ${dir}/pwned)\n`);
  const r = deploy({ SUSLIK_DEPLOY_ENV: file, OPENCLAW_HOST_DIR: '/srv/from-env' });
  assert.equal(r.status, 0, r.stderr);
  assert.ok(!fs.existsSync(path.join(dir, 'pwned')), 'values are never executed');
  assert.ok(r.calls.some((c) => c.startsWith('run --rm -v /srv/from-file:/h -v /srv/from-env/media/inbound:/inbound -v /srv/suslik-meetings:/m ')));
  assert.ok(composeUp(r.calls));
  // Each meetings folder is checked on the docker host, read-only, without creating it.
  for (const key of listed('MEETINGS_DIRS')) {
    assert.ok(r.calls.some((c) => c.includes(`--mount type=bind,src=${settings()[key]},dst=/d,readonly alpine:3 test -d /d`)), key);
  }
  // Health: both containers, the gateway reaching the meetings service by name, and the host port Caddy uses.
  for (const probe of ['exec suslik-gateway wget -qO- http://127.0.0.1:8000/healthz', 'exec suslik-meetings python',
    'exec suslik-gateway wget -qO- http://meetings:8000/healthz', 'run --rm --network host alpine:3 wget -qO- http://127.0.0.1:8792/healthz']) {
    assert.ok(r.calls.some((c) => c.startsWith(probe)), probe);
  }
  assert.match(r.stdout, /healthy/);
});

test("the gateway's copy of the upload token goes through stdin, never on a command line", () => {
  const r = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE });
  assert.equal(r.status, 0, r.stderr);
  assert.equal(r.token, `${TOKEN}\n`);
  assert.ok(r.calls.some((c) => c.startsWith('run --rm -i -v /srv/suslik-gateway/keys:/k alpine:3 ')));
  assert.ok(!r.calls.join('\n').includes(TOKEN));
});

test('a meetings folder missing on the docker host, or a short upload token, stops the deploy before compose', () => {
  const r = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE, SUSLIK_MEETINGS_ROSTER_DIR: '/srv/missing/roster' });
  assert.notEqual(r.status, 0);
  assert.match(r.stderr, /SUSLIK_MEETINGS_ROSTER_DIR=\/srv\/missing\/roster is not an existing directory/);
  const folders = listed('MEETINGS_DIRS').size;
  assert.equal(folderChecks(r.calls), folders);
  assert.ok(!r.calls.some((c) => c.startsWith('compose')), 'compose never called');
  const relative = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE, SUSLIK_MEETINGS_TIMELINE_DIR: 'vault/timeline' });
  assert.notEqual(relative.status, 0);
  assert.match(relative.stderr, /SUSLIK_MEETINGS_TIMELINE_DIR must be an absolute path/);
  assert.equal(folderChecks(relative.calls), folders - 1);
  const short = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { meetingsEnv: 'UPLOAD_TOKEN=short\n' });
  assert.notEqual(short.status, 0);
  assert.match(short.stderr, /UPLOAD_TOKEN .* at least 24 characters/);
  assert.equal(folderChecks(short.calls), folders);
  assert.ok(!short.calls.some((c) => c.startsWith('compose')));
});

test('another container on the meetings port stops the deploy before anything is changed', () => {
  const r = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { holders: 'old-meetings-1' });
  assert.notEqual(r.status, 0);
  assert.match(r.stderr, /port 8792 is held by: old-meetings-1/);
  assert.ok(!r.calls.some((c) => c.startsWith('compose') || c.includes('/k/') || c.includes('mkdir')));
  const ours = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { holders: 'suslik-meetings' });
  assert.equal(ours.status, 0, ours.stderr);
  assert.ok(composeUp(ours.calls));
});

test('the meetings folders fall back to their names in the old meetings env file when deploy/.env has none', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-deploy-env-'));
  const file = path.join(dir, 'deploy.env');
  const dirs = listed('MEETINGS_DIRS');
  fs.writeFileSync(file, fs.readFileSync(EXAMPLE, 'utf8').split('\n').filter((l) => !dirs.has(l.split('=')[0])).join('\n'));
  const old = [...dirs].map((k) => `MEETING_SYNC_${k.slice('SUSLIK_MEETINGS_'.length)}=/old/${k.toLowerCase()} # a comment`).join('\n');
  const r = deploy({ SUSLIK_DEPLOY_ENV: file }, { meetingsEnv: `UPLOAD_TOKEN=${TOKEN}\n${old}\n` });
  assert.equal(r.status, 0, r.stderr);
  for (const key of dirs) assert.ok(r.calls.some((c) => c.includes(`src=/old/${key.toLowerCase()},dst=/d`)), key);
  const none = deploy({ SUSLIK_DEPLOY_ENV: file });
  assert.notEqual(none.status, 0);
  for (const key of dirs) assert.match(none.stderr, new RegExp(`${key} is not set`));
});

test('a meetings env file this machine cannot read is copied through docker', () => {
  const missing = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-deploy-env-')), 'absent', '.env');
  assert.ok(!fs.existsSync(missing));
  const r = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE, SUSLIK_MEETINGS_ENV_FILE: missing });
  assert.ok(r.calls[0].startsWith(`run --rm --mount type=bind,src=${missing},dst=/e,readonly alpine:3 cat /e`));
  // The fake prints nothing for it, so there is no token: refused before compose.
  assert.notEqual(r.status, 0);
  assert.ok(!r.calls.some((c) => c.startsWith('compose')));
});

test('every variable the compose file requires is in .env.example and checked by deploy.sh', () => {
  const compose = fs.readFileSync(path.join(ROOT, 'deploy', 'docker-compose.yml'), 'utf8');
  const required = new Set([...compose.matchAll(/\$\{([A-Z_]+):\?/g)].map((m) => m[1]));
  const checked = new Set([...listed('REQUIRED'), ...listed('MEETINGS_DIRS')]);
  for (const key of required) {
    assert.ok(key in settings(), `${key} in deploy/.env.example`);
    assert.ok(checked.has(key), `${key} in deploy.sh REQUIRED or MEETINGS_DIRS`);
  }
});

test('without the compose plugin the standalone docker-compose deploys the same project', () => {
  const r = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { plugin: false });
  assert.equal(r.status, 0, r.stderr);
  assert.ok(r.calls.includes('docker-compose -p suslik-gateway -f deploy/docker-compose.yml up -d --remove-orphans'));
  assert.ok(!composeUp(r.calls));
  const plugin = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE });
  assert.ok(composeUp(plugin.calls));
  assert.ok(!plugin.calls.some((c) => c.startsWith('docker-compose')));
});

// Never during a live call (a deploy in the middle of a call cut it). The gateway says whether one is
// going on (suslik-admin live status); deploy.sh refuses, waits with --wait, or goes ahead only with --force.
const IDLE = '{"active":0,"sessions":[]}';
const CALL = '{"active":1,"sessions":[{"id":"c1","state":"open","mode":"call","app":"Zoom","startedAt":"2030-01-01T12:00:00.000Z","lastSeenSecondsAgo":12,"segments":40,"active":true}]}';
const built = (calls) => calls.some((c) => /^compose .* build --pull$/.test(c));

test('a live call stops the deploy before anything is built or restarted, and says which', () => {
  const r = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { live: [CALL] });
  assert.equal(r.status, 4, r.stderr);
  assert.match(r.stderr, /refusing: a live call is going on \(1\)/);
  assert.match(r.stderr, /"app":"Zoom"/);
  assert.match(r.stderr, /--wait/);
  assert.ok(!built(r.calls) && !composeUp(r.calls), r.calls.join('\n'));
  const idle = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { live: [IDLE] });
  assert.equal(idle.status, 0, idle.stderr);
  assert.ok(composeUp(idle.calls));
});

test('a call that starts while the images build is caught right before the restart', () => {
  const r = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { live: [IDLE, CALL] });
  assert.equal(r.status, 4, r.stderr);
  assert.ok(built(r.calls));
  assert.ok(!composeUp(r.calls));
  const up = r.calls.findIndex((c) => / up -d /.test(c));
  assert.equal(up, -1);
});

test('--wait waits for the call to end, then deploys; --force deploys without asking', () => {
  const r = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { live: [CALL, CALL, IDLE], args: ['--wait=5'] });
  assert.equal(r.status, 0, r.stderr);
  assert.equal(r.stdout.match(/waiting for it to end/g).length, 2);
  assert.ok(composeUp(r.calls));
  const askedAt = r.calls.map((c, i) => (c.includes('live status') ? i : -1)).filter((i) => i >= 0);
  assert.ok(askedAt.at(-1) < r.calls.findIndex((c) => / up -d /.test(c)), 'checked again right before the restart');
  const gaveUp = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { live: [CALL], args: ['--wait=0'] });
  assert.equal(gaveUp.status, 4);
  const forced = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { live: [CALL], args: ['--force'] });
  assert.equal(forced.status, 0, forced.stderr);
  assert.ok(composeUp(forced.calls));
  assert.ok(!forced.calls.some((c) => c.includes('live status')));
  assert.equal(deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { args: ['--now'] }).status, 2);
});

test('an older gateway without live status: its database is asked instead; no answer at all refuses', () => {
  const usage = 'commands: set-password | enroll-totp | devices';
  const old = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { live: [usage], fallback: CALL });
  assert.equal(old.status, 4, old.stderr);
  assert.ok(old.calls.some((c) => c.startsWith('exec suslik-gateway node -e ') && c.includes('live_sessions')));
  const oldIdle = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { live: [usage], fallback: IDLE });
  assert.equal(oldIdle.status, 0, oldIdle.stderr);
  const mute = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { live: [usage], fallback: '' });
  assert.equal(mute.status, 4);
  assert.match(mute.stderr, /cannot tell whether a live call is going on/);
  assert.ok(!composeUp(mute.calls));
  // No gateway running (a first deploy): nothing to cut.
  const fresh = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE });
  assert.equal(fresh.status, 0, fresh.stderr);
  assert.ok(!fresh.calls.some((c) => c.includes('live status')));
});
