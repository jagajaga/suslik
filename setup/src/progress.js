// SPDX-License-Identifier: AGPL-3.0-only
// Live progress of a setup (contract §3): a pure model fed by status answers, and its view.
import { backupProgress } from './backups.js';
import { signinProblem } from './signin.js';
import { field } from './ui.js';

const PROGRESS_MIN = 60000;
const PROGRESS_UNANSWERED_MS = 20 * PROGRESS_MIN;
const PROGRESS_SLOW_MS = 30 * PROGRESS_MIN;
// No answer yet after this long: the page says what usually causes it (a new cloud server answers in
// about 3 minutes: Docker, the download and the certificate; the cloud e2e of 2026-12-07 took 2 min 15 s).
export const PROGRESS_LATE_MS = 5 * PROGRESS_MIN;
const PROGRESS_POLL_WAITING_MS = 5000;
const PROGRESS_POLL_LIVE_MS = 3000;
const PROGRESS_DELETE_OP = 7;
const PROGRESS_ANSWERS_OP = 9;
const PROGRESS_POLL_KEEP_MS = 60000;
// A failed step on the user's own machine: the panel says "run the command again", and the page must see that run.
const PROGRESS_POLL_FAILED_MS = 10000;
// A lost or 5xx answers upload is sent again on a later status that still asks, after this
// long, doubling up to a minute.
const PROGRESS_ANSWERS_RETRY_MS = 3000;
const PROGRESS_ANSWERS_RETRY_MAX_MS = 60000;
// What the page saw, for a failure panel the server could not fill (it stopped answering): at
// most this many lines, the newest last.
const PROGRESS_JOURNAL_LINES = 40;
// After "Try again" (or new answers), the server takes the retry within a few seconds (it looks every
// 5 s); until then its status still says the step failed. That failure is not shown again for this long,
// so the panel does not come back with its buttons while the retry is on its way.
const PROGRESS_RETRY_GRACE_MS = 30000;

export const PROGRESS_LABELS = {
  boot: 'Booting',
  docker: 'Installing Docker',
  'fetch': 'Fetching Suslik',
  certificate: 'Secure address',
  install: 'Installing',
  database: 'Database',
  assistant: 'Assistant ready',
  backups: 'First backup',
  suslik: 'Suslik server ready',
};

export const PROGRESS_CONSOLES = {
  hetzner: 'https://console.hetzner.cloud/',
  digitalocean: 'https://cloud.digitalocean.com/droplets',
};

export const PROGRESS_TEXT = {
  refused: 'The server refused the setup code.',
  finished: 'This setup is finished and its result was already collected (an app connected, or a day passed). Sign in with the owner credentials instead.',
  unanswered: 'The server has not answered for 20 minutes.',
  slow: 'This is taking longer than usual.',
  deleted: 'Server deleted. Backup storage may still be billed separately.',
  startAgain: 'Start again',
  waiting: 'Waiting for the server to answer',
  // the failure panel's chip for the same wait: short enough to stay one line on a phone
  waitingStep: 'Waiting for an answer',
  reconnecting: 'Reconnecting…',
  deleting: 'Deleting…',
  sendingAnswers: 'Sending your answers…',
  answersError: 'Could not send your answers. Check them and try again.',
  answersRetrying: 'Could not reach the server with your answers; trying again…',
  answersRefused: 'The server did not take your answers',
  changeAnswers: 'Change answers',
  // The failure panel's chip, and the failed row, when setup stopped to ask for new answers (a refused key):
  // the step is not still running, it waits for the person.
  needsAnswers: 'Needs your answers',
  stopped: 'stopped',
  stoppedForAnswers: 'stopped: needs your answers',
  // The server asks again for answers this page already sent (it threw them away): the gate sends
  // them once, so the person sends them again from the AI step.
  answersAgain: 'Your server asks for your answers again. Check them and send them.',
  sendingKeys: 'Sending your extra keys to your server…',
  // The late round (status action keys, late): everything else is done, and the services step below still has open rows.
  servicesOpen: 'Choose services or continue without them.',
  sendingServices: 'Sending what you connected to your server…',
  // The provider says the new server is off: its cloud-init switches it off when setup stops before the
  // server can answer this page (the download, Docker, fetching Suslik, the certificate).
  switchedOff: 'Switched off',
  stoppedEarly: 'Setup stopped on your new server before it could report back, so the server switched itself off.',
  stoppedEarlyHint: 'It could not download Suslik, install Docker or get its secure address.',
  tryAgain: 'Replace server',
  tryAgainHint: 'Replacing deletes this server and creates a new one with the same settings.',
  late: 'This is taking longer than usual. Likely causes:',
};

// The waiting row's word when the page stopped waiting for a first answer, by failure kind; null: still waiting.
function progressWaitEnded(failure) {
  if (!failure) return null;
  if (failure.kind === 'stopped') return 'switched off';
  if (failure.kind === 'unanswered') return 'no answer';
  if (failure.kind === 'refused') return 'refused the code';
  return null;
}

// What usually keeps a server from answering for minutes, by mode (PROGRESS_LATE_MS).
export const PROGRESS_LATE_CAUSES = {
  cloud: [
    'The provider is slow to start the server.',
    'Downloads from GitHub or Docker are slow; the server retries them.',
    'The secure address (a Let\'s Encrypt certificate) is taking a while.',
  ],
  linux: [
    'Setup is not running on the machine: run the command, or look for an error in its terminal.',
    'Ports 80 and 443 are not open to the internet, so no certificate can be made.',
    'The address is not this machine\'s.',
  ],
};
// Signing in with the Claude subscription (status action `sign-in`), in plain words: what opens, what to click,
// what to bring back. `pasteSteps` when the server needs the code Claude shows (needs_code), `codeSteps` when
// the person types a code shown here into the provider's page instead (user_code).
export const PROGRESS_SIGNIN = {
  title: 'Sign in with your Claude account',
  waits: 'Use the link below so the code matches this server.',
  pasteSteps: [
    'Open Claude in a new tab and click Authorize.',
    'Claude shows a code. Copy all of it, including the #.',
    'Come back to this tab, paste the code and click Send.',
  ],
  codeSteps: [
    'Click Open the sign-in page. A page opens in a new tab: sign in with the account you pay for.',
    'When it asks for a code, type the code below (or copy it).',
    'Come back to this tab: setup goes on by itself.',
  ],
};

// The server asks for the "More features" keys (status action `keys`): asked again at most this
// often while it still asks (the gate sends them once, and again only after a failed upload).
export const PROGRESS_KEYS_RETRY_MS = 5000;

// The one place that knows the gate's output items. Returns a model input or null.
export function progressInputFromNote(note) {
  if (!note || typeof note !== 'object') return null;
  if (note.kind === 'status') {
    let body = null;
    if (note.body && note.body.length) {
      try { body = JSON.parse(new TextDecoder().decode(note.body)); } catch (e) { body = null; }
    }
    return { type: 'status', http: note.status, body };
  }
  if (note.kind === 'posted' && (note.op === 'signinCode' || note.op === 10)) return { type: 'signinPost', http: note.status };
  if ((note.kind === 'invalid' && note.what === 'sign-in code') || (note.kind === 'ignored' && note.why === 'server not shown')) {
    return { type: 'signinPost', http: 0 };
  }
  if (note.kind === 'serverKnown') return { type: 'server', id: note.id, name: note.name, host: note.host };
  if (note.kind === 'deleted') return { type: 'deleted' };
  if (note.kind === 'serverStopped') return { type: 'stopped' };
  if (note.kind === 'answersAccepted') return { type: 'answersAccepted' };
  if (note.kind === 'providerError' && (note.op === PROGRESS_ANSWERS_OP || note.op === 'linuxAnswers')) {
    return { type: 'answersError', http: typeof note.status === 'number' ? note.status : 0, message: progressServerError(note.body) };
  }
  if (note.kind === 'providerError' && (note.op === PROGRESS_DELETE_OP || note.op === 'delete')) return { type: 'deleteError' };
  return null;
}

// The server's own words for a refused upload (contract §3: a JSON body with `error`), if any.
function progressServerError(body) {
  if (!body || !body.length) return '';
  try {
    const e = JSON.parse(new TextDecoder().decode(body)).error;
    return typeof e === 'string' ? e.slice(0, 300) : '';
  } catch (e) {
    return '';
  }
}

// A 4xx: the server read the answers and refused them; sending them again will not help.
function progressAnswersRefused(err) {
  return Boolean(err) && err.http >= 400 && err.http < 500;
}

function progressFresh(input, now) {
  return {
    mode: input.mode === 'linux' ? 'linux' : 'cloud',
    provider: input.provider || null,
    server: null,
    startedAt: now,
    serverKnownAt: null,
    // { step, at } after "Try again": that step's failure is not shown again while the retry is on its way
    retrying: null,
    answered: false,
    lastAnswerAt: null,
    reconnecting: false,
    steps: [],
    runningSince: {},
    action: null,
    failure: null,
    done: null,
    doneEntered: false,
    deleted: false,
    deleteError: null,
    deleting: false,
    keeping: false,
    answersAccepted: false,
    answersError: false,
    rows: [],
    slow: null,
    late: false,
    // The server's own word on what makes this run slow (status `notice`: it builds images itself).
    notice: null,
    pollEveryMs: PROGRESS_POLL_WAITING_MS,
    // The page's own log: what it saw happen, each line once with how often (progressJournal).
    journal: [],
    seenStates: {},
    // The newest log tail a status carried (a failed step's), kept after a retry.
    lastLogTail: '',
  };
}

// A line for the page's own log. The same line again (the same outcome of another poll) only
// counts up, so 20 minutes of unanswered polls stay one line.
function progressJournal(m, now, text) {
  const last = m.journal.at(-1);
  if (last && last.text === text) {
    last.count += 1;
    last.last = now;
    return;
  }
  m.journal.push({ at: now, last: now, count: 1, text });
  if (m.journal.length > PROGRESS_JOURNAL_LINES) m.journal.splice(0, m.journal.length - PROGRESS_JOURNAL_LINES);
}

// Minutes and seconds since the progress started: the page's log needs no clock or time zone.
function progressClock(m, at) {
  const elapsed = at - m.startedAt;
  const secs = Math.max(0, Math.floor(elapsed / 1000));
  const mins = Math.floor(secs / 60);
  return '+' + mins + ':' + String(secs % 60).padStart(2, '0');
}

export function progressJournalText(m) {
  return m.journal.map((l) => progressClock(m, l.at) + ' ' + l.text
    + (l.count > 1 ? ' (' + l.count + ' times, the last at ' + progressClock(m, l.last) + ')' : '')).join('\n');
}

// The step a server that went silent stalled in: the last one its last status showed running, or
// the first one not done; before any answer, the page's own row (waiting for the first answer).
function progressStalledStep(m) {
  if (!m.answered) return 'waiting';
  const running = m.steps.filter((s) => s.state === 'running').at(-1);
  if (running) return String(running.id);
  const notDone = m.steps.find((s) => (s.state || 'pending') !== 'done');
  return notDone ? String(notDone.id) : null;
}

function progressConsole(m) {
  const provider = m.provider;
  return PROGRESS_CONSOLES[provider] || null;
}

// The server's failure message stands on its own line: a sentence, so it starts with a capital. The
// server writes it so (stack/setup/status.py sentence()); this holds for a server that does not.
function progressSentence(text) {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

// `retry: "answers"`: a retry throws the answers away and asks for them again (a key the provider
// refused, answers the installer rejected), so "Try again" alone would only wait. The page asks for
// new answers and sends them to the same server: a machine of the user's own, or a cloud server,
// which took its first answers in its cloud-init and asks the page for the new ones (no new server).
export const PROGRESS_CLOUD_ANSWERS_HINT = 'This server stays: enter the key again, or another one, and send it. Or delete the server and start over.';

function progressStepFailure(m, failed) {
  const cloud = m.mode === 'cloud';
  const answers = failed.retry === 'answers';
  return {
    kind: 'step',
    step: String(failed.step),
    message: progressSentence(String(failed.message || '')),
    logTail: String(failed.log_tail || ''),
    answers,
    actions: answers ? (cloud ? ['answers', 'delete'] : ['answers']) : cloud ? ['retry', 'delete'] : ['retry'],
    hint: answers ? (cloud ? PROGRESS_CLOUD_ANSWERS_HINT : null) : cloud ? null : 'Or fix the machine and run the command again.',
  };
}

// The buttons of a failure the server cannot report itself. "again": delete the server and create a
// new one with the same answers (cloud.js), the way out of a server that never came up.
function progressStopActions(kind) {
  if (kind === 'stopped') return ['again', 'delete'];
  if (kind === 'unanswered') return ['again', 'delete', 'keep'];
  if (kind === 'refused') return ['delete'];
  return [];
}

function progressStop(m, kind, message) {
  const cloud = m.mode === 'cloud';
  // A cloud server that stopped answering, switched itself off or refuses the setup code is still
  // billed: offer to delete it.
  const billed = cloud && (kind === 'unanswered' || kind === 'refused' || kind === 'stopped');
  // A server that went silent says nothing more: the panel names where it stalled and shows the
  // last log the page has, the server's own (a failed step's tail) or else the page's.
  const silent = kind === 'unanswered';
  const actions = billed ? progressStopActions(kind) : [];
  m.failure = {
    kind,
    step: silent ? progressStalledStep(m) : kind === 'stopped' ? 'stopped' : null,
    message,
    logTail: silent ? (m.lastLogTail || progressJournalText(m)) : '',
    actions,
    hint: kind === 'stopped' ? PROGRESS_TEXT.stoppedEarlyHint : null,
    serverName: m.server ? m.server.name : null,
    consoleUrl: billed ? progressConsole(m) : null,
  };
}

function progressApplyStatus(m, body, now) {
  m.answered = true;
  m.lastAnswerAt = now;
  m.reconnecting = false;
  m.steps = Array.isArray(body.steps) ? body.steps : [];
  m.action = body.action && typeof body.action === 'object' ? body.action : null;
  m.notice = typeof body.notice === 'string' && body.notice !== '' ? body.notice.slice(0, 300) : null;
  // where backups go and how its check and first backup went (backups.js backupProgress says it on the row)
  m.backup = body.backup && typeof body.backup === 'object' ? body.backup : null;
  m.keeping = false;
  if (!m.action) { m.answersAccepted = false; m.answersError = false; }
  for (const s of m.steps) {
    const id = s.id;
    if (s.state === 'running') {
      // From this page's own clock when it saw the step start: the server's `started` is on the server's clock, and
      // a few seconds of skew made "Database 4 s" turn into "2 s" once done. A step already running when the page
      // came (a reload) has only the server's time to go by.
      const sawStart = m.seenStates[id] !== undefined && m.seenStates[id] !== 'running';
      if (m.runningSince[id] === undefined) m.runningSince[id] = sawStart || typeof s.started !== 'number' ? now : s.started * 1000;
    }
    else delete m.runningSince[id];
  }
  for (const s of m.steps) {
    const id = s.id;
    const state = s.state || 'pending';
    const seen = m.seenStates[id];
    if (seen !== state && !(state === 'pending' && seen === undefined)) {
      progressJournal(m, now, (PROGRESS_LABELS[id] || String(id)) + ': ' + state);
    }
    m.seenStates[id] = state;
  }
  if (body.failed && body.failed.log_tail) m.lastLogTail = String(body.failed.log_tail);
  // The failure a retry is on its way for: shown as running until the server takes the retry. A server
  // that already redoes an earlier step (the install before the assistant) still lists the old failure:
  // that step waits again, and only the running one shows.
  const r = m.retrying;
  const redoing = Boolean(body.failed) && m.steps.some((s) => s.state === 'running');
  const stale = redoing || Boolean(r && body.failed && String(body.failed.step) === r.step && now - r.at < PROGRESS_RETRY_GRACE_MS);
  if (!body.failed || !stale) m.retrying = null;
  if (redoing) {
    m.steps = m.steps.map((s) => (s.state === 'failed' ? { ...s, state: 'pending' } : s));
  } else if (stale) {
    m.steps = m.steps.map((s) => (s.id === r.step && s.state === 'failed' ? { ...s, state: 'running' } : s));
    const id = r.step;
    if (m.runningSince[id] === undefined) m.runningSince[id] = r.at;
  }
  m.failure = body.failed && !stale ? progressStepFailure(m, body.failed) : null;
  if (body.done === true && body.result) {
    if (!m.done) m.doneEntered = true;
    m.done = body.result;
  }
}

function progressRows(m, now) {
  const rows = [];
  if (m.mode === 'cloud' && m.server) {
    rows.push({ id: 'created', label: 'Server created', state: 'done', elapsed: null });
  }
  if (!m.answered) {
    const since = m.serverKnownAt === null ? m.startedAt : m.serverKnownAt;
    const waited = now - since;
    // The wait is over once the page has given up on it: no spinner beside a failure or a deleted server.
    const why = progressWaitEnded(m.failure);
    if (why) rows.push({ id: 'waiting', label: PROGRESS_TEXT.waiting, state: 'failed', elapsed: null, note: why });
    else if (m.deleted) rows.push({ id: 'waiting', label: PROGRESS_TEXT.waiting, state: 'pending', elapsed: null, note: PROGRESS_TEXT.stopped });
    else rows.push({ id: 'waiting', label: PROGRESS_TEXT.waiting, state: 'running', elapsed: Math.floor(waited / PROGRESS_MIN) });
    return rows;
  }
  for (const s of m.steps) {
    const state = s.state || 'pending';
    const id = s.id;
    let elapsed = null;
    if (state === 'running' && m.runningSince[id] !== undefined) {
      const runMs = now - m.runningSince[id];
      elapsed = Math.floor(runMs / 1000);
    }
    // A step that finished the second it started (a run of setup.sh again skips what is done) shows no
    // time: "0 s" under three steps read as if nothing had happened.
    else if (typeof s.started === 'number' && typeof s.finished === 'number' && s.finished > s.started) elapsed = s.finished - s.started;
    // A failed step says so in words, not only with its mark: its label alone ("Installing") reads as
    // still going.
    const said = id === 'backups' && state !== 'pending' ? backupProgress(m.backup) : null;
    const note = state !== 'failed' ? said
      : m.failure && m.failure.answers && m.failure.step === id ? PROGRESS_TEXT.stoppedForAnswers : PROGRESS_TEXT.stopped;
    // Backups the owner chose not to have are skipped, not done: no tick beside "First backup".
    const shown = id === 'backups' && state === 'done' && m.backup && m.backup.state === 'off' ? 'skipped' : state;
    const waiting = id === 'assistant' && state === 'running' && m.action?.kind === 'sign-in';
    const label = waiting ? (m.action.provider === 'claude-subscription' ? 'Waiting for Claude sign-in' : 'Waiting for sign-in')
      : id === 'assistant' && state === 'running' ? 'Starting the assistant'
        : id === 'suslik' && state === 'running' ? 'Preparing your account'
          : PROGRESS_LABELS[id] || String(id);
    rows.push({ id: s.id, label, state: shown, elapsed: note ? null : elapsed, note });
  }
  return rows;
}

// A deleted server runs nothing any more: no row spins (the wait for its first answer included).
function progressRowsAfterDelete(rows) {
  return rows.map((r) => (r.state === 'running' ? { ...r, state: 'stopped', elapsed: null, note: PROGRESS_TEXT.stopped } : r));
}

// prev: null or the previous model. input: {type:'start', mode, provider} | {type:'server', id, name, host}
// | {type:'status', http, body} | {type:'netError'} | {type:'tick'} | {type:'retrying'} | {type:'deleted'}
// | {type:'deleteError'}. now: ms. Never mutates prev.
export function progressModel(prev, input, now) {
  if (!prev || input.type === 'start') return progressModelFinish(progressFresh(input, now), now);
  const m = structuredClone(prev);
  m.doneEntered = false;
  // Every failure but a step's is final (refused, finished, unanswered, stopped): only a step is retried.
  const frozen = m.deleted || m.done || (m.failure && m.failure.kind !== 'step');
  if (input.type === 'keep') {
    if (m.failure && m.failure.kind === 'unanswered') {
      m.failure = null;
      m.keeping = true;
      if (m.answered) m.lastAnswerAt = now; else m.serverKnownAt = now;
    }
  } else if (input.type === 'deleting') {
    m.deleting = true;
    m.deleteError = null;
  } else if (input.type === 'answersAccepted') {
    m.answersAccepted = true;
    m.answersError = false;
  } else if (input.type === 'answersSending') {
    m.answersError = false;
  } else if (input.type === 'answersError') {
    m.answersError = { http: input.http ?? 0, message: input.message ?? '' };
  } else if (input.type === 'deleted') {
    m.deleting = false;
    m.deleted = true;
    m.failure = null;
    m.deleteError = null;
    m.server = m.server ? { ...m.server } : null;
  } else if (input.type === 'deleteError') {
    m.deleting = false;
    m.deleteError = { serverName: m.server ? m.server.name : null, consoleUrl: progressConsole(m) };
  } else if (input.type === 'server') {
    m.server = { id: input.id, name: input.name, host: input.host || '' };
    if (m.serverKnownAt === null) m.serverKnownAt = now;
    if (m.server.host) progressJournal(m, now, (m.server.name ? 'Server ' + m.server.name + ' at ' : 'Server at ') + m.server.host);
  } else if (input.type === 'stopped') {
    // The provider says the server is off. Only a cloud server is looked up there; a finished or
    // deleted one is past caring.
    if (!m.done && !m.deleted && m.mode === 'cloud' && !(m.failure && m.failure.kind === 'stopped')) {
      progressJournal(m, now, 'The provider says the server is switched off');
      progressStop(m, 'stopped', PROGRESS_TEXT.stoppedEarly);
    }
  } else if (frozen) {
    // terminal: later answers change nothing
  } else if (input.type === 'retrying') {
    progressJournal(m, now, 'Trying the failed step again');
    m.retrying = m.failure && m.failure.kind === 'step' ? { step: m.failure.step, at: now } : m.retrying ?? null;
    m.failure = null;
    m.keeping = false;
    if (m.answered) m.lastAnswerAt = now;
  } else if (input.type === 'status') {
    if (input.http === 403) progressStop(m, 'refused', PROGRESS_TEXT.refused);
    else if (input.http === 410) progressStop(m, 'finished', PROGRESS_TEXT.finished);
    else if (input.http === 200 && input.body && typeof input.body === 'object') {
      if (!m.answered) progressJournal(m, now, 'The server answered');
      progressApplyStatus(m, input.body, now);
    } else {
      progressJournal(m, now, input.http ? 'The server\'s address answered HTTP ' + input.http : 'No answer from the server');
      if (m.answered) m.reconnecting = true;
    }
  } else if (input.type === 'netError') {
    progressJournal(m, now, 'No answer from the server');
    if (m.answered) m.reconnecting = true;
  }
  return progressModelFinish(m, now);
}

function progressModelFinish(m, now) {
  const silentSince = m.answered ? m.lastAnswerAt : m.serverKnownAt;
  const unfrozen = !m.deleted && !m.done && !m.failure;
  if (unfrozen && !m.keeping && silentSince !== null && now - silentSince >= PROGRESS_UNANSWERED_MS) {
    progressStop(m, 'unanswered', PROGRESS_TEXT.unanswered);
  }
  m.rows = m.deleted ? progressRowsAfterDelete(progressRows(m, now)) : progressRows(m, now);
  m.late = !m.deleted && !m.done && !m.failure && !m.answered && !m.keeping && silentSince !== null && now - silentSince >= PROGRESS_LATE_MS;
  m.slow = null;
  for (const id of Object.keys(m.runningSince)) {
    if (now - m.runningSince[id] > PROGRESS_SLOW_MS) m.slow = PROGRESS_TEXT.slow;
  }
  // Not a cloud server's: the owner may run the command again on the machine, which clears the failure
  // (a fresh install of v1.0.0-rc2 sat on the old failure after the rerun had finished setup).
  const rerunnable = m.failure && m.failure.kind === 'step' && m.mode !== 'cloud' && !m.deleted && !m.done;
  const stopped = m.deleted || m.done || m.failure;
  if (rerunnable) m.pollEveryMs = PROGRESS_POLL_FAILED_MS;
  else if (stopped) m.pollEveryMs = 0;
  else if (m.keeping) m.pollEveryMs = PROGRESS_POLL_KEEP_MS;
  else m.pollEveryMs = m.answered && !m.reconnecting ? PROGRESS_POLL_LIVE_MS : PROGRESS_POLL_WAITING_MS;
  return m;
}

// Setup is not going on: a failure is shown (until Try again) or the server is deleted. The card's
// heading and the stepper's time then say so instead of promising minutes (main.js, deps.onStopped).
export function progressStopped(m) {
  return Boolean(m && !m.done && (m.failure || m.deleted));
}

// ---- view ----------------------------------------------------------------------------------

// Literal tags only: the network lint refuses createElement with a variable.
function progressTag(doc, tag) {
  switch (tag) {
    case 'p': return doc.createElement('p');
    case 'span': return doc.createElement('span');
    case 'small': return doc.createElement('small');
    case 'strong': return doc.createElement('strong');
    case 'pre': return doc.createElement('pre');
    case 'ul': return doc.createElement('ul');
    case 'li': return doc.createElement('li');
    case 'label': return doc.createElement('label');
    case 'ol': return doc.createElement('ol');
    case 'details': return doc.createElement('details');
    case 'summary': return doc.createElement('summary');
    default: return doc.createElement('div');
  }
}

function progressEl(doc, tag, text, testid, className) {
  const e = progressTag(doc, tag);
  if (text !== undefined && text !== null) e.textContent = text;
  if (testid) e.setAttribute('data-testid', testid);
  if (className) e.setAttribute('class', className);
  return e;
}

// Buttons side by side, wrapping on a narrow screen.
function progressActions(doc, buttons) {
  const row = progressEl(doc, 'div', null, null, 'actions');
  row.append(...buttons);
  return row;
}

function progressSwap(slot, signature, build) {
  if (slot.sig === signature) return;
  slot.sig = signature;
  slot.el.replaceChildren(...build());
}

// deps: { api: {tick, retry, deleteServer, sendSigninCode, serverShown}, ui: {card, button}, onTryAgain?,
//   links: {safeLink, anchor}, clearResume, sendLinuxAnswers, sendKeys, subscribe(cb) -> unsubscribe, onDone(result),
//   mode, provider, now?, document? }
export function renderProgress(model, deps) {
  const doc = deps.document || globalThis.document;
  const now = deps.now || (() => Date.now());
  let m = model || progressModel(null, { type: 'start', mode: deps.mode, provider: deps.provider }, now());
  const root = progressEl(doc, 'div', null, null, 'progress');
  const slots = {};
  for (const name of ['address', 'confirm', 'failure', 'action', 'notice', 'rows']) {
    slots[name] = { el: progressEl(doc, 'div', null, null, 'progress-slot progress-' + name + '-slot'), sig: null };
    root.append(slots[name].el);
  }
  let timer = null;
  let disposed = false;
  let shownFor = null;
  let confirming = false;
  let doneSent = false;
  let clearedResume = false;
  let answersCalled = false;
  // The gate sends the answers once (again only after a failed upload, or from a fresh gate).
  let gateSentAnswers = false;
  let answersAgain = false;
  // "Change answers" on a failure that asks for them: once main.js has a fresh gate with the new
  // answers (it announces the server again) and that gate's first status comes, post the retry.
  let retryOnFreshGate = 'no';     // 'no' | 'wanted' | 'armed'
  // A cloud server asks again for answers only after the person sent new ones (answersChanged): its
  // first ones were in its cloud-init, and the same gate sends the new ones.
  let cloudResend = false;
  let answersRetryAt = 0;
  let answersBackoff = PROGRESS_ANSWERS_RETRY_MS;
  let keysNextAt = 0;
  let resumed = false;
  let checkingUntil = 0;
  let signinPost = null;
  let signinTimer = null;

  // Whether a server's `answers` action is the page's to answer.
  const asksPage = () => m.mode === 'linux' || cloudResend;

  function feed(input) {
    if (disposed || !input) return;
    if (input.type === 'signinPost') {
      if (signinPost) signinPost(input.http);
      return;
    }
    // A resumed setup may have one unsubmitted authorization from the old wizard.
    // Wait for the exchange before showing any new request or notification.
    if (input.type === 'status' && input.http === 200 && input.body?.action?.kind === 'sign-in'
        && input.body.action.provider === 'claude-subscription' && !input.body.failed && !input.body.done) {
      const body = input.body;
      if (!resumed) {
        resumed = true;
        const code = deps.resumeSignin?.();
        if (code && !body.signin_early && !body.action.error) {
          checkingUntil = now() + 35000;
          deps.api.sendSigninCode(code);
        }
      }
      if (body.signin_early === 'ok' || (!body.signin_early && !body.action.error && now() < checkingUntil)) {
        input = { ...input, body: { ...body, action: null, notice: 'Checking your Claude sign-in…' } };
      }
    }
    m = progressModel(m, input, now());
    // A failed upload is sent again: a refused one only once the answers change (main.js then
    // starts a fresh gate, which announces the server again), any other after a backoff.
    if (input.type === 'answersError') {
      answersCalled = false;
      gateSentAnswers = false;
      answersRetryAt = progressAnswersRefused(m.answersError) ? Infinity : now() + answersBackoff;
      answersBackoff = Math.min(answersBackoff * 2, PROGRESS_ANSWERS_RETRY_MAX_MS);
    }
    if (input.type === 'server') {
      shownFor = null; // a fresh gate: the address is announced again
      answersRetryAt = 0;
      answersCalled = false;
      gateSentAnswers = false;
      answersAgain = false;
      if (retryOnFreshGate === 'wanted') {
        // the new answers are on their way: the failure goes now, not when the server takes the retry
        retryOnFreshGate = 'armed';
        m = progressModel(m, { type: 'retrying' }, now());
      }
    }
    if (input.type === 'status' && retryOnFreshGate === 'armed') {
      retryOnFreshGate = 'no';
      deps.api.retry();
    }
    draw();
    if (m.done && !doneSent) { doneSent = true; if (deps.onDone) deps.onDone(m.done); }
    if (m.deleted && !clearedResume) { clearedResume = true; deps.clearResume(); }
    // An app has paired (or a day passed): the server answers 410 and nothing is left to resume.
    if (m.failure && m.failure.kind === 'finished' && !clearedResume) { clearedResume = true; deps.clearResume(); }
    if (m.action && m.action.kind === 'answers') {
      // Only on a status answer: the server asks, and the gate has its address shown.
      if (input.type === 'status' && !answersCalled && asksPage() && now() >= answersRetryAt) {
        answersCalled = true;
        if (gateSentAnswers) {
          // this gate will not send them again: ask the person (Change answers makes a fresh one)
          if (!answersAgain) { answersAgain = true; draw(); }
        } else {
          gateSentAnswers = true;
          if (m.answersError) { m = progressModel(m, { type: 'answersSending' }, now()); draw(); }
          deps.sendLinuxAnswers();
        }
      }
    } else {
      answersCalled = false;
      answersAgain = false;
      answersRetryAt = 0;
      answersBackoff = PROGRESS_ANSWERS_RETRY_MS;
    }
    const late = Boolean(!m.failure && !m.done && !m.deleted && m.action && m.action.kind === 'keys' && m.action.late);
    if (!m.failure && !m.done && !m.deleted && m.action?.kind === 'keys' && !m.action.late && input.type === 'status' && now() >= keysNextAt
        && typeof deps.sendKeys === 'function') {
      keysNextAt = now() + PROGRESS_KEYS_RETRY_MS;
      deps.sendKeys();
    }
    // The late round waits for the services step: explicit confirmation (main.js servicesReady).
    if (late && input.type === 'status' && now() >= keysNextAt && typeof deps.sendKeysLate === 'function'
        && (typeof deps.servicesReady !== 'function' || deps.servicesReady())) {
      keysNextAt = now() + PROGRESS_KEYS_RETRY_MS;
      deps.sendKeysLate();
    }
    if (typeof deps.onAction === 'function' && input.type === 'status') deps.onAction(m.action, m);
    schedule();
  }

  function schedule() {
    if (timer !== null) { clearTimeout(timer); timer = null; }
    if (disposed || !m.pollEveryMs) return;
    timer = setTimeout(() => { timer = null; feed({ type: 'tick' }); deps.api.tick(); }, m.pollEveryMs);
  }

  function consoleLink(url) {
    const safe = url ? deps.links.safeLink(url) : null;
    return safe ? deps.links.anchor('your provider console', safe) : null;
  }

  function drawAddress() {
    const host = m.server && m.server.host;
    progressSwap(slots.address, host || '', () => {
      if (!host) return [];
      const line = progressEl(doc, 'p', null, null, 'progress-address');
      line.append(progressEl(doc, 'span', 'Server address'), progressEl(doc, 'strong', host, 'server-address'));
      return [line];
    });
    if (host && shownFor !== host) { shownFor = host; deps.api.serverShown(host); }
  }

  function drawRows() {
    progressSwap(slots.rows, JSON.stringify(m.rows), () => {
      const ul = progressEl(doc, 'ul', null, null, 'progress-steps');
      for (const r of m.rows) {
        const li = progressEl(doc, 'li', null, 'progress-step-' + r.id);
        li.setAttribute('data-state', r.state);
        li.append(progressEl(doc, 'span', r.label));
        if (r.note) li.append(progressEl(doc, 'small', r.note));
        else if (r.elapsed !== null) li.append(progressEl(doc, 'small', r.id === 'waiting' ? (r.elapsed < 1 ? '<1 min' : r.elapsed + ' min') : r.elapsed + ' s'));
        ul.append(li);
      }
      return [ul];
    });
  }

  function answersNotice() {
    const err = m.answersError;
    if (!err) return PROGRESS_TEXT.sendingAnswers;
    if (!progressAnswersRefused(err)) return PROGRESS_TEXT.answersRetrying;
    return err.message ? PROGRESS_TEXT.answersRefused + ': ' + err.message : PROGRESS_TEXT.answersError;
  }

  function drawNotice() {
    let text = null;
    let change = false;
    if (m.deleted) text = PROGRESS_TEXT.deleted;
    else if (m.deleting) text = PROGRESS_TEXT.deleting;
    else if (m.action && m.action.kind === 'answers' && asksPage() && !m.answersAccepted && answersAgain && !m.failure) {
      text = PROGRESS_TEXT.answersAgain;
      change = typeof deps.onChangeAnswers === 'function';
    }
    else if (m.action && m.action.kind === 'answers' && asksPage() && !m.answersAccepted) {
      text = answersNotice();
      change = progressAnswersRefused(m.answersError) && typeof deps.onChangeAnswers === 'function';
    }
    else if (m.action && m.action.kind === 'keys' && m.action.late && !m.failure) {
      text = typeof deps.servicesReady === 'function' && !deps.servicesReady() ? PROGRESS_TEXT.servicesOpen : PROGRESS_TEXT.sendingServices;
    }
    else if (m.action && m.action.kind === 'keys' && !m.failure) text = PROGRESS_TEXT.sendingKeys;
    else if (m.reconnecting && !m.failure) text = PROGRESS_TEXT.reconnecting;
    else if (m.notice && !m.failure && !m.done) text = m.notice;
    else if (m.slow) text = m.slow;
    else if (m.late) text = PROGRESS_TEXT.late;
    const causes = text === PROGRESS_TEXT.late ? (m.mode === 'linux' ? PROGRESS_LATE_CAUSES.linux : PROGRESS_LATE_CAUSES.cloud) : null;
    // A deleted server: a new one from the start (the AI step again), not a reload.
    const again = Boolean(m.deleted) && typeof deps.onStartAgain === 'function';
    progressSwap(slots.notice, (text || '') + (change ? '+change' : '') + (again ? '+again' : ''), () => {
      if (!text) return [];
      let kids;
      if (causes) {
        const box = progressEl(doc, 'div', null, 'progress-late', 'message info');
        const list = progressEl(doc, 'ul', null, null, 'causes');
        for (const c of causes) list.append(progressEl(doc, 'li', c));
        box.append(progressEl(doc, 'p', text), list);
        kids = [box];
      } else {
        kids = [progressEl(doc, 'p', text, null, change ? 'message error' : 'message info')];
      }
      if (again) {
        const b = deps.ui.button(PROGRESS_TEXT.startAgain, () => deps.onStartAgain());
        b.setAttribute('data-testid', 'progress-start-again');
        kids.push(b);
      }
      if (change) {
        const b = deps.ui.button(PROGRESS_TEXT.changeAnswers, () => deps.onChangeAnswers());
        b.setAttribute('data-testid', 'answers-change');
        kids.push(b);
      }
      return kids;
    });
  }

  function drawAction() {
    const a = m.done || m.failure || m.deleted ? null : m.action;
    const sig = a ? JSON.stringify(a) : '';
    if (slots.action.sig === sig) return;
    slots.action.sig = sig;
    signinPost = null;
    clearTimeout(signinTimer);
    const kids = [];
    if (a && a.kind === 'sign-in') {
      // Its own box with a heading, and what happens in plain words, step by step: the setup waits here.
      const box = progressEl(doc, 'div', null, 'signin-box', 'needs-box');
      box.append(progressEl(doc, 'strong', PROGRESS_SIGNIN.title));
      box.append(progressEl(doc, 'p', PROGRESS_SIGNIN.waits));
      const list = progressEl(doc, 'ol', null, 'signin-steps', 'click-path');
      for (const step of a.needs_code ? PROGRESS_SIGNIN.pasteSteps : PROGRESS_SIGNIN.codeSteps) list.append(progressEl(doc, 'li', step));
      box.append(list);
      const safe = deps.links.safeLink(a.url);
      if (safe) {
        const link = deps.links.anchor('Open the sign-in page', safe);
        link.setAttribute('data-testid', 'signin-url');
        link.setAttribute('class', 'button open-site');
        box.append(link);
      }
      if (a.user_code) {
        box.append(progressEl(doc, 'strong', a.user_code, 'signin-user-code'));
        box.append(deps.ui.button('Copy code', () => { if (globalThis.navigator && navigator.clipboard) navigator.clipboard.writeText(a.user_code); }));
      }
      if (a.needs_code) {
        const label = field({ label: 'Paste the code Claude shows', testid: 'signin-paste', secret: true }, doc);
        const codeInput = label.lastElementChild;
        const feedback = progressEl(doc, 'div', null, 'signin-feedback');
        feedback.setAttribute('role', 'status');
        const state = safe && new URL(safe).searchParams.get('state');
        const send = deps.ui.button('Send', () => {
          if (send.disabled) return;
          const code = codeInput.value.trim();
          const problem = signinProblem(code, { state });
          if (problem) { show(problem); return; }
          codeInput.value = '';
          show('Sending your code…', true);
          deps.api.sendSigninCode(code);
        });
        send.setAttribute('data-testid', 'signin-send');
        function show(text, pending = false) {
          clearTimeout(signinTimer);
          if (pending) signinTimer = setTimeout(() => {
            show('Sign-in is still unconfirmed. Open the link above for a fresh code and try again.');
          }, 30000);
          codeInput.disabled = send.disabled = pending;
          feedback.hidden = false;
          feedback.replaceChildren(progressEl(doc, 'p', text, null, pending ? 'message info' : 'message error'));
        }
        // A 204 acknowledges delivery only. The server removes the action once Claude accepts.
        // Never repeat a pasted code or arbitrary server text in feedback.
        feedback.hidden = true;
        if (a.error) {
          const reason = String(a.error);
          if (reason.includes('another sign-in')) show('That code is from another sign-in. Use the tab opened from this page.');
          else if (reason.includes('could not reach Claude')) show('Your server could not reach Claude. Check the connection before trying again.');
          else if (reason.includes('temporarily unavailable')) show('Claude sign-in is temporarily unavailable. Try again later.');
          else show('Claude refused that code. Use the sign-in link above to try again.');
        }
        signinPost = (http) => {
          if (!send.disabled) return; // the earlier automatic submission has its own status
          if (http === 204) show('Your server received the code. Checking with Claude…', true);
          else if (http === 409) show('The sign-in request changed. Wait for the page to update, then use the current link.');
          else show('Delivery wasn’t confirmed. Check your connection and send the code again.');
        };
        box.append(label, send, feedback);
      }
      kids.push(box);
    }
    slots.action.el.replaceChildren(...kids);
  }

  function drawFailure() {
    const f = m.failure;
    const e = m.deleteError;
    const sig = JSON.stringify([f, e, confirming]);
    if (slots.failure.sig === sig) return;
    slots.failure.sig = sig;
    const kids = [];
    let log = null;
    if (f) {
      const box = progressEl(doc, 'div', null, 'failure', 'failure');
      box.setAttribute('data-kind', f.kind);
      if (f.step) {
        const stepId = f.step;
        const label = f.answers ? PROGRESS_TEXT.needsAnswers
          : PROGRESS_LABELS[stepId] || (stepId === 'waiting' ? PROGRESS_TEXT.waitingStep
            : stepId === 'stopped' ? PROGRESS_TEXT.switchedOff : String(stepId));
        const chip = progressEl(doc, 'strong', label, 'failure-step', 'chip');
        chip.setAttribute('data-step', f.step);
        box.append(chip);
      }
      box.append(progressEl(doc, 'p', f.message));
      const again = f.actions.includes('again') && typeof deps.onTryAgain === 'function';
      const hint = [f.hint, again ? PROGRESS_TEXT.tryAgainHint : null].filter(Boolean).join(' ');
      // A server that switched itself off has no log to show: why, and what Try again does, come first.
      const hintFirst = f.kind === 'stopped';
      if (hint && hintFirst) box.append(progressEl(doc, 'p', hint));
      // A failure the person fixes with new answers (a refused key) says it in its sentence: the log line
      // ("checking the Anthropic API key: HTTP 401") adds nothing for her, so it waits under a closed
      // "Details" (ui.js disclosure's look), under the buttons. Any other failure shows its log tail at once.
      let details = null;
      if (f.logTail && f.answers) {
        details = progressEl(doc, 'details', null, 'failure-details', 'disclosure');
        const summary = progressEl(doc, 'summary');
        summary.append(progressEl(doc, 'span', 'Details', null, 'disclosure-title'));
        const inner = progressEl(doc, 'div', null, null, 'disclosure-body');
        inner.append(log = progressEl(doc, 'pre', f.logTail, 'failure-log', 'log'));
        details.append(summary, inner);
      } else if (f.logTail) box.append(log = progressEl(doc, 'pre', f.logTail, 'failure-log', 'log'));
      if (f.serverName) box.append(progressEl(doc, 'p', 'Server: ' + f.serverName));
      const link = consoleLink(f.consoleUrl);
      if (link) {
        const line = progressEl(doc, 'p', 'See it in ');
        line.append(link, progressEl(doc, 'span', '.'));
        box.append(line);
      }
      if (hint && !hintFirst) box.append(progressEl(doc, 'p', hint));
      const buttons = [];
      if (again && !confirming) {
        const b = deps.ui.button(PROGRESS_TEXT.tryAgain, () => { confirming = 'replace'; draw(); });
        b.setAttribute('data-testid', 'failure-again');
        buttons.push(b);
      }
      if (f.actions.includes('retry')) {
        const b = deps.ui.button('Try again', () => { feed({ type: 'retrying' }); deps.api.retry(); });
        b.setAttribute('data-testid', 'failure-retry');
        buttons.push(b);
      }
      if (f.actions.includes('answers') && typeof deps.onChangeAnswers === 'function') {
        // Linux: main.js makes a fresh gate, which announces the server again (then the retry goes); cloud:
        // the same gate, and main.js calls answersChanged once the new answers are in it.
        const b = deps.ui.button(PROGRESS_TEXT.changeAnswers, () => { if (m.mode === 'linux') retryOnFreshGate = 'wanted'; deps.onChangeAnswers(); });
        b.setAttribute('data-testid', 'failure-change');
        buttons.push(b);
      }
      if (f.actions.includes('delete') && !confirming) {
        const b = deps.ui.button('Delete server', () => { confirming = true; draw(); }, { kind: 'quiet' });
        b.setAttribute('data-testid', 'failure-delete-server');
        buttons.push(b);
      }
      if (f.actions.includes('keep')) {
        buttons.push(deps.ui.button('Keep it', () => { confirming = false; feed({ type: 'keep' }); }, { kind: 'quiet' }));
      }
      if (buttons.length && !confirming && !m.deleting) box.append(progressActions(doc, buttons));
      if (details) box.append(details);           // last: what to do comes first
      kids.push(box);
    }
    if (e) {
      const box = progressEl(doc, 'div', null, null, 'failure');
      const line = progressEl(doc, 'p', 'Could not delete ' + (e.serverName || 'the server') + '. Delete it in ');
      const link = consoleLink(e.consoleUrl);
      if (link) line.append(link, progressEl(doc, 'span', '.'));
      box.append(line);
      kids.push(box);
    }
    slots.failure.el.replaceChildren(...kids);
    // A tail is read from its end: the last lines say what failed.
    if (log && log.isConnected) {
      log.scrollTop = log.scrollHeight;
      const mark = () => { if (log.scrollTop > 1) log.setAttribute('data-scrolled', ''); else log.removeAttribute('data-scrolled'); };
      mark();
      if (typeof log.addEventListener === 'function') log.addEventListener('scroll', mark, { passive: true });
    }
  }

  function drawConfirm() {
    const name = m.server ? m.server.name : 'this server';
    if (!m.failure || m.deleted || m.deleting) confirming = false;
    const replace = confirming === 'replace';
    const sig = confirming ? String(confirming) + name : '';
    progressSwap(slots.confirm, sig, () => {
      if (!sig) return [];
      const box = progressEl(doc, 'div', null, null, 'failure');
      box.append(progressEl(doc, 'p', (replace ? 'Delete and replace ' : 'Delete ') + name + '? This permanently removes its data. Backup storage may still be billed separately.'));
      const confirm = deps.ui.button((replace ? 'Delete and replace ' : 'Delete ') + name, () => {
        if (!confirming || m.deleting || m.deleted || !m.failure) return;
        confirming = false;
        if (replace) {
          if (deps.onTryAgain()) feed({ type: 'deleting' });
          else draw();
        } else {
          feed({ type: 'deleting' });
          deps.api.deleteServer();
        }
      }, { kind: 'danger' });
      confirm.setAttribute('data-testid', replace ? 'confirm-replace' : 'confirm-delete');
      box.append(progressActions(doc, [
        confirm,
        deps.ui.button('Cancel', () => { confirming = false; draw(); }, { kind: 'quiet' }),
      ]));
      return [box];
    });
  }

  let shownStopped = false;
  function draw() {
    drawAddress(); drawRows(); drawNotice(); drawAction(); drawFailure(); drawConfirm();
    const stopped = progressStopped(m);
    if (stopped !== shownStopped) {
      shownStopped = stopped;
      if (typeof deps.onStopped === 'function') deps.onStopped(stopped);
    }
  }

  const unsubscribe = deps.subscribe((note) => feed(progressInputFromNote(note)));
  draw();
  schedule();

  return {
    element: root,
    // Cloud: the person put new answers in the gate (main.js). The failure goes, the retry is posted now,
    // and when the server asks for the answers this gate sends the new ones.
    answersChanged() {
      if (disposed || m.mode === 'linux') return;
      cloudResend = true;
      answersCalled = false;
      gateSentAnswers = false;
      answersAgain = false;
      answersRetryAt = 0;
      answersBackoff = PROGRESS_ANSWERS_RETRY_MS;
      // only a failed step waits for a retry (a server that refused an upload still asks, and gets them)
      if (m.failure && m.failure.kind === 'step') {
        feed({ type: 'retrying' });
        deps.api.retry();
      } else draw();
    },
    dispose() {
      disposed = true;
      clearTimeout(signinTimer);
      if (timer !== null) clearTimeout(timer);
      if (typeof unsubscribe === 'function') unsubscribe();
    },
  };
}
