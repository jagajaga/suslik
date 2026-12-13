#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-only

// Owner administration, run on the server:  docker exec -it suslik-gateway suslik-admin <command>
//   set-password     prompt for a new password (input hidden)
//   enroll-totp      create a new authenticator secret and show it as a QR code
//   devices          list signed-in devices
//   revoke <id>      sign a device out
//   status           enrollment and OpenClaw pairing state
//   test-user create [name]   make a throwaway account (JSON with its password + TOTP key on stdout;
//                              redirect it to a file, it is shown nowhere else)
//   test-user list | test-user delete <id>   (delete also removes its chats and OpenClaw sessions)
//   notify-test [deviceId]   a test notification to a device (default: the owner's most recent one),
//                            by Google push if it has a token and over its live socket if open;
//                            prints which path was used and Google's answer
//   setup-owner      first-run owner password + authenticator, one line of JSON {username, password, totp_uri}; exit 3 if already set up
//   pair-code        a one-time code (15 min, 5 devices) to pair an app; one line of JSON {pair_code, pair_expires}
//                    (--setup: the setup page's, valid a day until its first device pairs, then 15 min more)
//   setup-link       a one-time "Sign in with Google" link's token for the setup page (an hour, one use); one line of
//                    JSON {token, expires} (scripts/setup_boot.py puts the link in the setup status)
//   delete-messages <chatId> <messageId>...   hide messages of a chat on all its owner's devices
//   attach-file <chatId> <messageId> <media path>   attach a file from OpenClaw's media directory
//                            (e.g. outbound/report---<uuid>.pdf) to a bot message: shown on every
//                            device, posted once to the chat's Telegram topic if the message is there
//                            (--no-telegram: the app only)
//   resync <chatId> [limit]   read the chat's last transcript rows again (default 200): files its replies
//                            named that were not attached then (e.g. from the bot's workspace) are attached now
//   live status      live calls a deploy would cut: one line of JSON {active, sessions [{id, state, mode, app,
//                            startedAt, lastSeenSecondsAgo, segments, active}]}; exit 3 while one is going on
//                            (open and heard from in the last 10 min, or being saved), else 0 (deploy/deploy.sh)
//   merge-duplicates [--apply]   bot replies shown twice (a run's rows plus a copy of its joined final text):
//                            lists each copy and the message it merges into; --apply merges them (card, star,
//                            files, quotes move over) and removes the copies on every device
import readline from 'node:readline';
import qrcode from 'qrcode-terminal';
import { loadConfig } from './config.js';
import { openDb } from './db.js';
import { Auth, matchTotp, newTotpSecret, otpauthUri, base32Encode } from './auth.js';
import { liveStatus } from './live.js';

const config = loadConfig();
const db = openDb(config.dbPath);
const auth = new Auth({ db, config });

function ask (question, { hidden = false } = {}) {
  return new Promise((resolve) => {
    const rl = readline.createInterface({ input: process.stdin, output: process.stdout, terminal: true });
    if (hidden) {
      rl._writeToOutput = (s) => { if (s.includes(question)) rl.output.write(s); };
    }
    rl.question(question, (a) => { rl.close(); if (hidden) process.stdout.write('\n'); resolve(a); });
  });
}

async function internal (method, url, body) {
  const r = await fetch(`http://127.0.0.1:${config.internalPort}${url}`, {
    method, headers: body ? { 'content-type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined,
  });
  const j = await r.json();
  if (!r.ok) { console.error(j.error || r.status); process.exit(1); }
  return j;
}

const [cmd, arg, arg2] = process.argv.slice(2);
switch (cmd) {
  case 'set-password': {
    const a = await ask('New password: ', { hidden: true });
    const b = await ask('Repeat: ', { hidden: true });
    if (a !== b) { console.error('Passwords differ.'); process.exit(1); }
    try { auth.setPassword(a); } catch (e) { console.error(e.message); process.exit(1); }
    console.log('Password saved (scrypt hash).');
    break;
  }
  case 'enroll-totp': {
    const secret = newTotpSecret();
    const uri = otpauthUri(secret, config.ownerName);
    console.log('Scan with your authenticator app:\n');
    qrcode.generate(uri, { small: true });
    console.log(`\nOr enter this key manually: ${base32Encode(secret)}\n`);
    const code = await ask('Enter the 6-digit code it shows to confirm: ');
    if (matchTotp(secret, code.trim()) < 0) { console.error('Code does not match; nothing saved.'); process.exit(1); }
    auth.setTotpSecret(secret);
    console.log('Authenticator saved (encrypted at rest).');
    break;
  }
  case 'devices':
    console.table(auth.devices().map((d) => ({ ...d, created_at: new Date(d.created_at * 1000).toISOString(), last_seen_at: new Date(d.last_seen_at * 1000).toISOString() })));
    break;
  case 'revoke':
    auth.revokeDevice(Number(arg));
    console.log(`Device ${arg} signed out.`);
    break;
  case 'status':
    console.log(JSON.stringify({ enrolled: auth.isEnrolled(), devices: auth.devices().filter((d) => !d.revoked_at).length }, null, 2));
    break;
  case 'delete-messages':
    console.log(JSON.stringify(await internal('POST', `/internal/chats/${Number(arg)}/messages/delete`, { messageIds: process.argv.slice(4).map(Number) })));
    break;
  case 'attach-file':
    console.log((await internal('POST', `/internal/chats/${Number(arg)}/messages/${Number(arg2)}/attach`, { media: process.argv[5], telegram: !process.argv.includes('--no-telegram') })).changed ? 'attached' : 'already attached');
    break;
  case 'resync':
    console.log(JSON.stringify(await internal('POST', `/internal/chats/${Number(arg)}/resync`, { limit: Number(arg2) || 200 })));
    break;
  case 'merge-duplicates': {
    const r = await internal('POST', '/internal/messages/merge-duplicates', { apply: process.argv.includes('--apply') });
    for (const m of r.merged) console.log(`${r.apply ? 'merged ' : 'would merge'} chat ${m.chatId} message ${m.copy} -> ${m.keep} (${m.kind}${m.carried?.length ? `; ${m.carried.join(', ')}` : ''})`);
    for (const m of r.skipped) console.log(`left     chat ${m.chatId} message ${m.copy}: ${m.why}`);
    console.log(`${r.merged.length} ${r.apply ? 'merged' : 'to merge'}, ${r.skipped.length} left`);
    break;
  }
  case 'test-user':
    if (arg === 'create') console.log(JSON.stringify(await internal('POST', '/internal/test-users', { name: arg2 || 'test' })));
    else if (arg === 'delete') console.log(JSON.stringify(await internal('DELETE', `/internal/test-users/${Number(arg2)}`)));
    else console.table((await internal('GET', '/internal/users')).users);
    break;
  case 'tts':
    // tts usage | tts grant <test user id> (read aloud for a live check; the grant goes with the account)
    if (arg === 'grant') console.log(JSON.stringify(await internal('POST', `/internal/tts-grants/${Number(arg2)}`)));
    else console.log(JSON.stringify(await internal('GET', '/internal/tts/usage'), null, 2));
    break;
  case 'folders': {
    // folders <user> (list) | folders organise <user> (re-sort now, wait for it, then list)
    const uid = Number(arg === 'organise' ? arg2 : arg) || 1;
    if (arg === 'organise') {
      await internal('POST', `/internal/folders/${uid}/organise`);
      let now;
      do { await new Promise((r) => setTimeout(r, 5000)); now = await internal('GET', `/internal/folders/${uid}`); } while (now.building);
    }
    const v = await internal('GET', `/internal/folders/${uid}`);
    for (const f of v.folders) console.log(`${f.id}\t${f.kind || '-'}\t${f.origin}\t${f.chatIds.length}\t${f.emoji} ${f.title}`);
    for (const s of v.suggestions) console.log(`suggestion ${s.id}: ${s.text}${s.reason ? ` (${s.reason})` : ''}`);
    break;
  }
  case 'pair-code':
    // --setup: the setup page's code, valid a day; its 15 minutes start when the first device pairs (pairing.js)
    console.log(JSON.stringify(await internal('POST', '/internal/pair/codes', { setup: process.argv.includes('--setup') })));
    break;
  case 'setup-link':
    console.log(JSON.stringify(await internal('POST', '/internal/setup/link', {})));
    break;
  case 'setup-owner': {
    // Prints {username, password, totp_uri} once; exit code 3 when the owner is already set up.
    const r = await fetch(`http://127.0.0.1:${config.internalPort}/internal/setup/owner`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: '{}' });
    if (r.status === 409) { console.error('The owner is already set up'); process.exit(3); }
    if (!r.ok) { console.error(`setup-owner failed: ${r.status} ${await r.text()}`); process.exit(1); }
    console.log(JSON.stringify(await r.json()));
    break;
  }
  case 'live': {
    if (arg !== 'status') { console.error('usage: suslik-admin live status'); process.exit(2); }
    const st = liveStatus(db);
    console.log(JSON.stringify(st));
    db.close();
    process.exit(st.active ? 3 : 0);
  }
  case 'notify-test':
    console.log(JSON.stringify(await internal('POST', '/internal/notify-test', arg ? { deviceId: Number(arg) } : {}), null, 2));
    break;
  default:
    console.log('commands: set-password | enroll-totp | devices | revoke <id> | status | resync <chatId> [limit] | merge-duplicates [--apply] | test-user create|list|delete | pair-code | setup-link | setup-owner | notify-test [deviceId] | live status | tts usage|grant <id> | folders [organise] <userId>');
}
db.close();
