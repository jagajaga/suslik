// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { VoiceTaskNotes, voiceChange, isTaskRead } from '../src/voice-tasks.js';

test('voiceChange: only async voice changes are noted', () => {
  assert.deepEqual(voiceChange('POST', '/v1/recordings/r1/speakers/2/name?async=true'), { recording: 'r1', speaker: 2, voice: null, action: 'name' });
  assert.deepEqual(voiceChange('POST', '/v1/recordings/r1/speakers/0/not?x=1&async=1'), { recording: 'r1', speaker: 0, voice: null, action: 'not' });
  assert.deepEqual(voiceChange('POST', '/v1/voices/voice%2D9/merge?async=true'), { recording: null, speaker: null, voice: 'voice-9', action: 'merge' });
  assert.equal(voiceChange('POST', '/v1/voices/voice-9/name'), null, 'synchronous');
  assert.equal(voiceChange('POST', '/v1/voices/voice-9/name?async=false'), null);
  assert.equal(voiceChange('GET', '/v1/voices/voice-9/name?async=true'), null);
  assert.equal(voiceChange('POST', '/v1/voices/voice-9/unname?async=true'), null, 'unname has no task');
  assert.equal(voiceChange('POST', '/v1/recordings/r1/lines?async=true'), null);
  assert.equal(isTaskRead('GET', '/v1/voices/tasks'), true);
  assert.equal(isTaskRead('GET', '/v1/voices/tasks/vt-1?x=1'), true);
  assert.equal(isTaskRead('GET', '/v1/voices/tasks/vt-1/more'), false);
  assert.equal(isTaskRead('POST', '/v1/voices/tasks'), false);
});

test('VoiceTaskNotes: remembers the pick, annotates one task or a list, forgets old ones', () => {
  let now = 1_000_000;
  const n = new VoiceTaskNotes({ now: () => now });
  const change = { recording: 'r1', speaker: 1, voice: null, action: 'name' };
  n.remember(change, Buffer.from(JSON.stringify({ name: ' Ian ', person_id: 'p_1' })), { id: 'vt-a' });
  n.remember({ ...change, action: 'not' }, Buffer.from('{"person":"me"}'), { id: 'vt-b' });
  n.remember({ voice: 'v1', action: 'merge' }, Buffer.from('{"into":"v2"}'), { id: 'vt-c' });
  n.remember(change, Buffer.from('not json'), { id: 'vt-d' });
  assert.equal(n.remember(change, Buffer.from('{}'), { detail: 'no id' }), null);
  assert.equal(n.asked('vt-a').name, 'Ian');
  assert.equal(n.asked('vt-a').person, 'p_1');
  assert.equal(n.asked('vt-b').person, 'me');
  assert.equal(n.asked('vt-c').person, 'v2');
  assert.equal(n.asked('vt-d').name, null, 'a body it cannot read still notes the meeting and speaker');
  assert.equal(n.asked('vt-d').recording, 'r1');
  assert.equal(n.annotate({ id: 'vt-a', status: 'done' }).asked.speaker, 1);
  assert.equal(n.annotate({ id: 'vt-a', asked: 'server' }).asked, 'server', "the meetings service's own field wins");
  assert.deepEqual(n.annotate({ tasks: [{ id: 'vt-x' }] }), { tasks: [{ id: 'vt-x' }] });
  assert.equal(n.annotate(null), null);
  now += 2 * 60 * 60 * 1000 + 1;
  n.remember(change, Buffer.from('{}'), { id: 'vt-new' });
  assert.equal(n.asked('vt-a'), null, 'older than two hours');
  assert.ok(n.asked('vt-new'));
  for (let i = 0; i < 250; i++) n.remember(change, Buffer.from('{}'), { id: `vt-${i}` });
  assert.equal(n.byId.size, 200, 'at most 200');
  assert.equal(n.asked('vt-0'), null, 'oldest go first');
  assert.ok(n.asked('vt-249'));
});
