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

/**
 * Runs deploy.sh with a fake `docker` that logs its arguments and succeeds (healthz answers at once), except:
 * a `run` mounting a path containing "/missing" fails (no such host folder), `ps` prints `holders`, and what the
 * token write gets on stdin is kept apart. The meetings env file is a readable local file unless `env` names another.
 * With `plugin: false` the fake has no `compose` command, and a fake standalone `docker-compose` logs as "docker-compose …".
 */
function deploy (env, { holders = '', meetingsEnv = `UPLOAD_TOKEN=${TOKEN}\n`, plugin = true } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-deploy-'));
  const log = path.join(dir, 'docker.log');
  const stdin = path.join(dir, 'token.stdin');
  fs.writeFileSync(path.join(dir, 'meetings.env'), meetingsEnv);
  fs.writeFileSync(path.join(dir, 'docker'), `#!/bin/sh
echo "$*" >> '${log}'
case "$*" in
  compose\\ *) ${plugin ? 'exit 0' : 'exit 1'} ;;
  *src=*/missing*) exit 1 ;;
  ps\\ *) printf '%s' '${holders}'; [ -n '${holders}' ] && echo ;;
  *meetings.token*) cat > '${stdin}' ;;
esac
exit 0
`, { mode: 0o755 });
  fs.writeFileSync(path.join(dir, 'docker-compose'), `#!/bin/sh
echo "docker-compose $*" >> '${log}'
exit 0
`, { mode: 0o755 });
  const r = spawnSync('bash', [SCRIPT], { encoding: 'utf8',
    env: { PATH: `${dir}:${process.env.PATH}`, SUSLIK_MEETINGS_ENV_FILE: path.join(dir, 'meetings.env'), ...env } });
  return { ...r, calls: fs.existsSync(log) ? fs.readFileSync(log, 'utf8').trim().split('\n') : [],
    token: fs.existsSync(stdin) ? fs.readFileSync(stdin, 'utf8') : null };
}

const settings = () => Object.fromEntries(fs.readFileSync(EXAMPLE, 'utf8').split('\n')
  .filter((l) => /^[A-Z_]+=/.test(l)).map((l) => [l.slice(0, l.indexOf('=')), l.slice(l.indexOf('=') + 1)]));
const script = () => fs.readFileSync(SCRIPT, 'utf8');
const listed = (name) => new Set(script().match(new RegExp(`${name}=\\(([^)]*)\\)`))[1].split(/\s+/).filter(Boolean));
const composeUp = (calls) => calls.some((c) => /^compose -p suslik-gateway -f deploy\/docker-compose\.yml up -d --remove-orphans$/.test(c));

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
  assert.ok(!r.calls.some((c) => c.startsWith('compose')), 'compose never called');
  const relative = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE, SUSLIK_MEETINGS_TIMELINE_DIR: 'vault/timeline' });
  assert.notEqual(relative.status, 0);
  assert.match(relative.stderr, /SUSLIK_MEETINGS_TIMELINE_DIR must be an absolute path/);
  const short = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE }, { meetingsEnv: 'UPLOAD_TOKEN=short\n' });
  assert.notEqual(short.status, 0);
  assert.match(short.stderr, /UPLOAD_TOKEN .* at least 24 characters/);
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
  const r = deploy({ SUSLIK_DEPLOY_ENV: EXAMPLE, SUSLIK_MEETINGS_ENV_FILE: '/srv/suslik-meetings/.env' });
  assert.ok(r.calls[0].startsWith('run --rm --mount type=bind,src=/srv/suslik-meetings/.env,dst=/e,readonly alpine:3 cat /e'));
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
