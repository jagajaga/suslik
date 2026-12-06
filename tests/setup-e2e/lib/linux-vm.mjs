// SPDX-License-Identifier: AGPL-3.0-only
// The throwaway VM of the Linux scenario: create it (labelled for cleanup), reach it over ssh, and
// run the page's command on it. Host keys are accepted on first use into a file next to the run's
// key (the run's temp dir), never into the user's own known_hosts.
import {execFile, spawn} from 'node:child_process';
import path from 'node:path';
import {RUN_LABEL} from './cleanup.mjs';
import {baseEnv} from './env.mjs';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// `suffix` tells apart two VMs of one run (names are unique in a project).
export async function createVm(client, {runId, sshPublicKey, location, serverType, suffix = ''}) {
  const labels = {[RUN_LABEL]: runId};
  const {ssh_key: key} = await client.post('/ssh_keys', {name: `suslik-e2e-${runId}${suffix}`, public_key: sshPublicKey, labels});
  const {server} = await client.post('/servers', {
    name: `suslik-e2e-vm-${runId}${suffix}`.toLowerCase().replace(/[^a-z0-9-]/g, '-'),
    server_type: serverType, location, image: 'ubuntu-24.04', ssh_keys: [key.id], labels, start_after_create: true,
  });
  return {id: server.id, ipv4: server.public_net.ipv4.ip};
}

const common = (keyPath) => [
  '-i', keyPath, '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=accept-new',
  '-o', `UserKnownHostsFile=${path.join(path.dirname(keyPath), 'known_hosts')}`,
  '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'LogLevel=ERROR',
];

export const sshArgs = (ip, keyPath, cmd) => [...common(keyPath), `root@${ip}`, cmd];
export const scpArgs = (ip, keyPath, files, dest) => [...common(keyPath), ...files, `root@${ip}:${dest}`];

// `input` goes to the remote command's stdin: that is how anything secret travels.
export function ssh(ip, keyPath, cmd, {input, timeoutMs = 120_000} = {}) {
  return new Promise((resolve) => {
    const child = spawn('ssh', sshArgs(ip, keyPath, cmd), {stdio: ['pipe', 'pipe', 'pipe'], env: baseEnv()});
    let stdout = '';
    const timer = setTimeout(() => child.kill('SIGKILL'), timeoutMs);
    child.stdout.on('data', (d) => { stdout += d; });
    child.stderr.on('data', () => {}); // never surfaced: ssh may echo the command line
    child.on('error', () => { clearTimeout(timer); resolve({code: 255, stdout}); });
    child.on('close', (code) => { clearTimeout(timer); resolve({code: code ?? 255, stdout}); });
    child.stdin.on('error', () => {});
    child.stdin.end(input ?? '');
  });
}

export function scp(ip, keyPath, files, dest) {
  return new Promise((resolve, reject) => {
    execFile('scp', scpArgs(ip, keyPath, files, dest), {env: baseEnv()}, (e) => (e ? reject(new Error('scp failed')) : resolve()));
  });
}

export async function waitForSsh(ip, keyPath, {sshFn = ssh, timeoutMs = 300_000, pollMs = 5000} = {}) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    if ((await sshFn(ip, keyPath, 'true', {timeoutMs: 20_000})).code === 0) return;
    if (Date.now() + pollMs > deadline) throw new Error('the VM did not accept ssh in time');
    await sleep(pollMs);
  }
}

const UNIT = 'suslik-e2e-setup';
const OUT = '/var/log/suslik-e2e-setup.out';
const RAN = '/var/tmp/e2e-setup.sh.ran';
// A curl in front of the real one keeps a copy of exactly the bytes the command piped into sh: the
// first download only (setup.sh), every later one passes straight through. Paths are parameters
// for the unit test, which runs the script itself.
export const curlWrapper = ({curl = '/usr/bin/curl', ran = RAN} = {}) =>
  `#!/bin/bash\nset -o pipefail\nif [ -e ${ran} ]; then exec ${curl} "$@"; fi\n${curl} "$@" | tee ${ran}\n`;

// Runs the page's command verbatim as a transient unit, so it outlives the ssh session. Returns the
// address setup.sh printed and the SHA-256 of the setup.sh it ran.
export async function runSetupCommand({ssh: sshFn = ssh, ip, keyPath, command, fetchToken, pollMs = 5000, timeoutMs = 900_000}) {
  const put = async (file, content, mode) => {
    const r = await sshFn(ip, keyPath, `umask 077 && cat > ${file} && chmod ${mode} ${file}`, {input: content});
    if (r.code !== 0) throw new Error(`could not write ${file} on the VM`);
  };
  await sshFn(ip, keyPath, 'mkdir -p /opt/e2e-bin');
  await put('/opt/e2e-bin/curl', curlWrapper(), '755');
  await put('/root/e2e-command.sh', `set -o pipefail\n${command}\n`, '700');
  const props = ['-p', `Environment=PATH=/opt/e2e-bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`,
    '-p', `StandardOutput=append:${OUT}`, '-p', `StandardError=append:${OUT}`];
  if (fetchToken) {
    await put('/root/e2e.env', `SUSLIK_FETCH_TOKEN=${fetchToken}\n`, '600');
    props.push('-p', 'EnvironmentFile=/root/e2e.env');
  }
  const started = await sshFn(ip, keyPath, `systemd-run --unit ${UNIT} ${props.join(' ')} bash /root/e2e-command.sh`);
  if (started.code !== 0) throw new Error('could not start the setup command on the VM');

  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const found = await sshFn(ip, keyPath, `grep -Eo 'https://[A-Za-z0-9.-]+\\.sslip\\.io' ${OUT} | head -n 1`);
    const address = found.stdout.trim();
    if (address) {
      const sha = await sshFn(ip, keyPath, `sha256sum ${RAN}`);
      const setupSha256 = sha.stdout.trim().split(/\s+/)[0];
      if (!/^[0-9a-f]{64}$/.test(setupSha256)) throw new Error('could not hash the setup.sh the command ran');
      return {address, setupSha256};
    }
    if ((await sshFn(ip, keyPath, `systemctl is-failed ${UNIT}`)).code === 0) {
      const tail = await sshFn(ip, keyPath, `tail -n 20 ${OUT}`);
      throw new Error(`the setup command failed on the VM: ${tail.stdout.trim()}`);
    }
    if (Date.now() + pollMs > deadline) throw new Error('setup.sh printed no address in time');
    await sleep(pollMs);
  }
}

// When the Linux scenario fails: what the VM looks like, for the person reading the run. Only
// states, sizes and the setup's own logs (which setup_boot.py has already redacted); never the
// answers, the environment of a container or the assistant's own logs. The caller redacts again.
export const DIAGNOSTICS = [
  'echo "== uptime"; uptime',
  'echo "== memory"; free -m',
  'echo "== disk"; df -h / | tail -n 1',
  'echo "== out of memory"; dmesg -T 2>/dev/null | grep -iE "out of memory|killed process|oom-kill" | tail -n 8',
  'echo "== containers"; docker ps -a --format "{{.Names}}\\t{{.Status}}"',
  'echo "== listening"; ss -ltn | grep -E ":(80|443|8790) " || true',
  'echo "== status from the machine"; curl -sk -o /dev/null -w "%{http_code}\\n" --max-time 10 https://127.0.0.1/setup/status || true',
  'for s in public-edge setup-status setup-edge; do c=$(docker ps -a --format "{{.Names}}" | grep -m1 -- "$s"); [ -n "$c" ] && { echo "== $c (last 25 lines)"; docker logs --tail 25 "$c" 2>&1; }; done',
  'for f in /var/lib/suslik-setup.private/logs/*.log; do [ -f "$f" ] && { echo "== $f (last 25 lines)"; tail -n 25 "$f"; }; done',
  // the connector framework's chain: what each connector's last run wrote (out/status.json: counts and hosts, never
  // a value), the feeder's log, and the scheduler's lines about either
  'cd /opt/suslik 2>/dev/null && { d=$(sed -n "s/^DATA_DIR=\\"\\{0,1\\}\\([^\\"]*\\)\\"\\{0,1\\}$/\\1/p" config/instance.env | head -n 1); echo "== connectors (registry and last runs)"; cat "$d/home/.local/state/suslik/connectors/registry.json" 2>/dev/null; echo; for f in "$d"/home/.local/state/suslik/connectors/*/out/status.json; do [ -f "$f" ] && { echo "-- $f"; cat "$f"; echo; }; done; echo "== connectors-incremental.log (last 40 lines)"; tail -n 40 connectors-incremental.log 2>/dev/null; c=$(docker ps -a --format "{{.Names}}" | grep -m1 -- "-scheduler-"); [ -n "$c" ] && { echo "== $c (connector lines)"; docker logs --tail 400 "$c" 2>&1 | grep -iE "connector|feed" | tail -n 30; }; }',
].join('; ');

export async function diagnose({ssh: sshFn = ssh, ip, keyPath}) {
  const r = await sshFn(ip, keyPath, DIAGNOSTICS, {timeoutMs: 90_000});
  return r.stdout.trim() || `(no answer over ssh, exit ${r.code})`;
}

// When the Linux scenario passes: where its time went, for the person reading the run. When each
// setup step started and ended, how long each command of the install step took, and the shape of
// the assistant's first conversations: for every transcript event its time, type, role, the types
// of its content blocks (with tool names) and its token counts. Never a text, an argument or a
// tool's output: numbers, names and types only.
export const TIMINGS = [
  'echo "== setup steps (epoch seconds)"; cat /var/lib/suslik-setup/progress 2>/dev/null',
  'for f in install prefetch; do echo "== $f"; grep -E "^(\\$ |exit -?[0-9]+ after )" /var/lib/suslik-setup.private/logs/$f.log 2>/dev/null | cut -c1-200; done',
].join('; ');

export const TRANSCRIPT_SHAPE = String.raw`
import datetime, json, sqlite3
DB = "/opt/suslik/openclaw/agents/main/agent/openclaw-agent.sqlite"
def hms(ms):
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3]
con = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)
print("== the assistant's transcript (shape only)")
rows = con.execute("select session_id, seq, event_json, created_at from transcript_events order by created_at, seq limit 300")
for sid, seq, raw, at in rows:
    out = [hms(at), sid[:8], str(seq)]
    if raw is None:
        print(" ".join(out + ["(compressed)"]))
        continue
    e = json.loads(raw)
    out.append(str(e.get("type")))
    if e.get("type") == "message":
        m = e.get("message") or {}
        out.append(str(m.get("role")))
        blocks = m.get("content") if isinstance(m.get("content"), list) else []
        out.append(",".join(str(b.get("type")) + (":" + str(b.get("name")) if b.get("name") else "") for b in blocks if isinstance(b, dict)))
        if m.get("toolName"):
            out.append("tool=" + str(m.get("toolName")))
        usage = m.get("usage") if isinstance(m.get("usage"), dict) else {}
        nums = {k: v for k, v in usage.items() if isinstance(v, (int, float))}
        if nums:
            out.append("usage=" + json.dumps(nums, separators=(",", ":")))
        if m.get("stopReason"):
            out.append("stop=" + str(m.get("stopReason")))
    elif e.get("type") == "custom":
        out.append(str(e.get("customType")))
    elif e.get("type") == "thinking_level_change":
        out.append(str(e.get("thinkingLevel")))
    print(" ".join(out))
print("== the assistant's runs")
for sid, raw, at in con.execute("select session_id, event_json, created_at from trajectory_runtime_events order by created_at, seq limit 300"):
    print(hms(at), sid[:8], json.loads(raw).get("type"))
`;

export async function timings({ssh: sshFn = ssh, ip, keyPath}) {
  const a = await sshFn(ip, keyPath, TIMINGS, {timeoutMs: 60_000});
  const b = await sshFn(ip, keyPath, 'python3 -I -', {input: TRANSCRIPT_SHAPE, timeoutMs: 60_000});
  return [a.stdout.trim() || `(no timings, exit ${a.code})`, b.stdout.trim() || `(no transcript shape, exit ${b.code})`].join('\n');
}

// While setup runs: the VM's memory and load, and its biggest containers, every `everyMs`. Each
// sample is one short line for the log; the last `keep` are kept in full for a failure.
export const SAMPLE = [
  'free -m | awk \'NR==2{printf "mem used %s of %s MB, available %s; ", $3, $2, $7} NR==3{printf "swap used %s of %s MB; ", $3, $2}\'',
  'printf "load %s\\n" "$(cut -d" " -f1-3 /proc/loadavg)"',
  'docker stats --no-stream --format "{{.MemUsage}}\\t{{.Name}}" 2>/dev/null | sort -h -r | head -n 6',
].join('; ');

export function sampleVm({ssh: sshFn = ssh, ip, keyPath, everyMs = 30_000, keep = 6, log = () => {}}) {
  const samples = [];
  let stopped = false;
  let timer = null;
  const tick = async () => {
    const r = await sshFn(ip, keyPath, SAMPLE, {timeoutMs: 20_000});
    const at = new Date().toISOString().slice(11, 19);
    const text = r.code === 0 ? r.stdout.trim() : `no answer over ssh (exit ${r.code})`;
    samples.push(`${at} ${text}`);
    if (samples.length > keep) samples.shift();
    log(`vm ${at} ${text.split('\n')[0]}`);
    if (!stopped) timer = setTimeout(tick, everyMs);
  };
  timer = setTimeout(tick, 0);
  return {
    samples,
    stop() {
      stopped = true;
      clearTimeout(timer);
    },
  };
}
