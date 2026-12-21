// SPDX-License-Identifier: AGPL-3.0-only
// The "More features" keys: what the step asks, refuses and sends, and that the gate, the wire, the
// page and the server name the same keys.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { test } from 'node:test';
import { KEY_GROUPS, KEY_NAMES, KEYS_MADE, KEYS_NOT_ASKED, featuresOff, keyEvents, keyTestId, keyValue, keysModel } from '../src/keys.js';
import { FEATURE_KEY_CODES } from '../src/wire.js';
import { BACKUP_KEY_NAMES } from '../src/backups.js';
import { safeLink } from '../src/links.js';
import { doneAddLater, doneModel } from '../src/done.js';

const repo = join(import.meta.dirname, '../..');
const WA = '1234 5678 9012 3456 7890 1234 5678 9012 3456 7890 1234 5678 9012 3456 7890 1234';

test('the page, the wire, the gate and the server list the same keys, in the same order', () => {
  const lean = readFileSync(join(repo, 'setup/gate/Gate/Encode.lean'), 'utf8');
  const envNames = [...lean.slice(lean.indexOf('def FeatureKey.envName')).split('\n\n')[0].matchAll(/=> b!"([A-Z0-9_]+)"/g)].map((m) => m[1]);
  const part = readFileSync(join(repo, 'setup/gate/Gate/Part.lean'), 'utf8');
  const all = part.slice(part.indexOf('def FeatureKey.all')).split('\n\n')[0].split(':=')[1];
  const order = [...all.matchAll(/\.([a-zA-Z]+)/g)].map((m) => m[1]);
  const ctors = [...lean.slice(lean.indexOf('def FeatureKey.envName')).split('\n\n')[0].matchAll(/\| \.([a-zA-Z]+) =>/g)].map((m) => m[1]);
  const byCtor = Object.fromEntries(ctors.map((c, i) => [c, envNames[i]]));
  const status = readFileSync(join(repo, 'stack/setup/status.py'), 'utf8');
  const server = [...status.slice(status.indexOf('FEATURE_KEYS = (')).split(')')[0].matchAll(/"([A-Z0-9_]+)"/g)].map((m) => m[1]);
  // where backups go (backups.js) travels as four more keys of the same kind
  // and the services to finish in the app (services.js), which the page fills in itself
  const taken = [...KEY_NAMES, ...KEYS_NOT_ASKED, ...BACKUP_KEY_NAMES, ...KEYS_MADE].sort();
  assert.equal(KEY_NAMES.length, 9);
  assert.equal(FEATURE_KEY_CODES.DEEPSEEK_API_KEY, undefined);
  assert.equal(safeLink('https://platform.deepseek.com/api_keys'), null);
  assert.deepEqual(keyEvents({ DEEPSEEK_API_KEY: 'retired' }), []);
  assert.ok(!KEYS_NOT_ASKED.some((k) => KEY_NAMES.includes(k)), 'a key is asked or not asked, never both');
  assert.deepEqual(KEYS_MADE, ['CONNECT_IN_APP']);
  assert.deepEqual(taken, [...envNames].sort(), 'keys.js and Gate/Encode.lean FeatureKey.envName');
  assert.deepEqual(order.map((c) => byCtor[c]), server, 'the gate keys file order is status.py FEATURE_KEYS');
  assert.deepEqual(Object.keys(FEATURE_KEY_CODES).sort(), taken, 'wire.js');
  assert.deepEqual([...server].sort(), taken, 'stack/setup/status.py FEATURE_KEYS');
});

test('every key says what it unlocks, where to get it and what stays off; its link is allowed', () => {
  for (const g of KEY_GROUPS) {
    assert.ok(g.title && g.blurb, g.id);
    for (const k of g.keys) {
      assert.ok(k.label && k.unlocks, k.name);
      assert.ok(k.pair || k.skip, `${k.name} has a skip disclaimer`);
      assert.ok(k.pair || k.link || k.where, `${k.name} says where to get it`);
      if (k.link) assert.equal(safeLink(k.link), k.link, k.link);
    }
  }
});

test('Fireflies is asked, for meeting notes, with a link to where its key is; no key is left unasked', () => {
  assert.deepEqual(KEYS_NOT_ASKED, []);
  assert.ok(KEY_NAMES.includes('FIREFLIES_API_KEY'));
  assert.equal(safeLink('https://app.fireflies.ai/integrations/custom/fireflies'), 'https://app.fireflies.ai/integrations/custom/fireflies');
  assert.equal(safeLink('https://app.fireflies.ai/settings'), null, 'only the page with the key');
});

test('sign-ins a key cannot replace are lines that point to the app, not fields', () => {
  const later = KEY_GROUPS.flatMap((g) => g.later).join('\n');
  for (const what of ['Settings ▸ Connections ▸ Gmail and Calendar', 'nothing is imported until you turn one on',
    'one more device on your account', 'nothing is sent to WhatsApp', 'Settings ▸ Connections ▸ Telegram bot', '@BotFather',
    'Settings ▸ Connections ▸ Tailscale']) assert.ok(later.includes(what), what);
  assert.ok(!KEY_NAMES.includes('TELEGRAM_BOT_TOKEN') && !KEY_NAMES.some((n) => n.startsWith('GOOGLE_REFRESH_TOKEN')));
});

test('nothing typed is ready and sends nothing, not even SETUP_KEYS', () => {
  assert.deepEqual(keysModel({}), { given: [], errors: {}, ready: true });
  assert.deepEqual(keyEvents({}), []);
  assert.deepEqual(keyEvents({ SERPAPI_KEY: '   ' }), []);
});

test('a key goes in as a secret by its server name, then SETUP_KEYS=yes', () => {
  assert.deepEqual(keyEvents({ SERPAPI_KEY: ' sp_abc.123 ' }), [
    { kind: 'setSecret', key: 'SERPAPI_KEY', value: 'sp_abc.123' },
    { kind: 'setAnswer', key: 'setupKeys', value: 'yes' },
  ]);
});

test('bad values and half pairs are refused before anything is sent', () => {
  assert.equal(keysModel({ SERPAPI_KEY: 'a b' }).errors.SERPAPI_KEY, 'A key has only letters, digits and _ . : / + = -');
  assert.ok(keysModel({ SERPAPI_KEY: 'a$b' }).errors.SERPAPI_KEY);
  assert.ok(keysModel({ SERPAPI_KEY: 'x'.repeat(513) }).errors.SERPAPI_KEY);
  assert.equal(keysModel({ WHATSAPP_DECRYPTION_KEY: '1234' }).errors.WHATSAPP_DECRYPTION_KEY, 'That is not a 64-character key (0-9, a-f).');
  assert.ok(keysModel({ WHATSAPP_DECRYPTION_KEY: 'g'.repeat(64) }).errors.WHATSAPP_DECRYPTION_KEY);
  assert.equal(keysModel({ TG_API_ID: 'abc', TG_API_HASH: 'f00' }).errors.TG_API_ID, 'The api_id is a number.');
  assert.equal(keysModel({ GOOGLE_OAUTH_CLIENT_ID: 'id.apps.googleusercontent.com' }).errors.GOOGLE_OAUTH_CLIENT_SECRET,
    'Needed with the Google OAuth client ID.');
  assert.throws(() => keyEvents({ WHATSAPP_DECRYPTION_KEY: '1' }), /not ready/);
});

test('the WhatsApp key is 64 hex characters, kept lower-case with its letters, in groups or not', () => {
  const hex = '9E1F-04ab 7c3d-5E6F 8a9b 0c1d 2e3f 4a5b\n6c7d 8e9f 0a1b 2c3d 4e5f 6a7b 8c9d 0e1f';
  assert.equal(keyValue('WHATSAPP_DECRYPTION_KEY', hex), '9e1f04ab7c3d5e6f8a9b0c1d2e3f4a5b6c7d8e9f0a1b2c3d4e5f6a7b8c9d0e1f');
  assert.ok(keysModel({ WHATSAPP_DECRYPTION_KEY: hex }).ready);
  assert.ok(!keysModel({ WHATSAPP_DECRYPTION_KEY: hex.slice(1) }).ready);
});

test('the WhatsApp key may be pasted with its spaces', () => {
  assert.equal(keyValue('WHATSAPP_DECRYPTION_KEY', WA), WA.replaceAll(' ', ''));
  assert.ok(keysModel({ WHATSAPP_DECRYPTION_KEY: WA }).ready);
  assert.equal(keyEvents({ WHATSAPP_DECRYPTION_KEY: WA })[0].value.length, 64);
});

test('field test ids are the key names', () => {
  assert.equal(keyTestId('TRAVELPAYOUTS_TOKEN'), 'more-key-travelpayouts-token');
});

test('the done screen groups what the server says is off and shows how to add a key', () => {
  assert.deepEqual(featuresOff(undefined), []);
  assert.deepEqual(featuresOff(['FIREFLIES_API_KEY', 'SERPAPI_KEY', 'NOT_A_KEY']), [
    { title: 'Flight search', keys: ['SERPAPI_KEY'] },
    { title: 'Meeting notes', keys: ['FIREFLIES_API_KEY'] },
  ]);
  const result = { server_url: 'https://x.sslip.io', pair_code: 'ABCDEFGH', pair_expires: 2e9, graph: 'on',
    owner: { username: 'o', password: 'p', totp_uri: 'otpauth://totp/x?secret=AB' }, features_off: ['SERPAPI_KEY'] };
  const m = doneModel(result, 0);
  assert.deepEqual(m.featuresOff.map((g) => g.title), ['Flight search']);
  assert.equal(doneAddLater(m.featuresOff), 'Add or change a key later in the Suslik app: Settings ▸ Secrets. Accounts are connected there too: Settings ▸ Connections.');
  assert.deepEqual(doneModel({ ...result, features_off: [] }, 0).featuresOff, []);
});
