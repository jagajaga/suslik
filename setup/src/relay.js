// SPDX-License-Identifier: AGPL-3.0-only
// The Linux command reports the machine's address back to this page by itself, so nothing is copied back from the
// terminal. Once its status endpoint answers, setup on the machine posts `{"v":1,"address","mac"}` to ntfy.sh, a public
// relay, under a topic made from the setup code; the page polls that topic through the gate (pollRelay) and takes
// the address only when its mac checks out: HMAC-SHA256 keyed with the setup code, which the relay never sees (the
// topic is a one-way hash of it). The relay can therefore read the address (which becomes public anyway, in the
// certificate's name) but cannot put another one in. The address then goes to the gate as if typed (setLinuxServer),
// and the gate shows it before anything is sent there. The machine's side: scripts/setup_boot.py (relay vectors in
// test/relay.test.mjs are the server's own).
export const RELAY_NOTE = 'This page finds the machine by itself once the command is running: setup there sends its address back through ntfy.sh, a public relay, signed with your setup code. Nothing else goes through it.';

const RELAY_TOPIC_PREFIX = 'suslik-relay-topic\n';
const RELAY_MAC_PREFIX = 'suslik-relay\n';
const HEX_RE = new RegExp('^[0-9a-f]{64}$');
const ADDRESS_RE = new RegExp('^[A-Za-z0-9.:/-]{7,200}$');

function hex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

const enc = (t) => new TextEncoder().encode(t);

// The topic for a setup code: the first 32 hex digits of SHA-256("suslik-relay-topic\n" + code).
export async function relayTopic(code, subtle) {
  const s = subtle ?? crypto.subtle;
  return hex(new Uint8Array(await s.digest('SHA-256', enc(RELAY_TOPIC_PREFIX + code)))).slice(0, 32);
}

export async function relayMac(code, address, subtle) {
  const s = subtle ?? crypto.subtle;
  const key = await s.importKey('raw', enc(code), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  return hex(new Uint8Array(await s.sign('HMAC', key, enc(RELAY_MAC_PREFIX + address))));
}

// Compares two hex strings in time that does not depend on where they differ.
function sameHex(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

// The newest address in a poll's answer (ntfy's JSON lines, each a message whose text is the report) whose mac is
// right for this setup code; null when there is none. Anything else in the answer is ignored.
export async function relayAddress(body, code, subtle) {
  const text = typeof body === 'string' ? body : new TextDecoder().decode(body ?? new Uint8Array());
  let found = null;
  for (const line of text.split('\n')) {
    let report = null;
    try {
      const m = JSON.parse(line);
      if (!m || m.event !== 'message' || typeof m.message !== 'string') continue;
      report = JSON.parse(m.message);
    } catch (e) {
      continue;
    }
    if (!report || report.v !== 1 || typeof report.address !== 'string' || typeof report.mac !== 'string') continue;
    if (!ADDRESS_RE.test(report.address) || !HEX_RE.test(report.mac)) continue;
    if (sameHex(await relayMac(code, report.address, subtle), report.mac)) found = report.address;
  }
  return found;
}
