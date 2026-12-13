// SPDX-License-Identifier: AGPL-3.0-only
// The page's gate api: one function per user action, each sending the gate the event for it
// (the shapes are wire.js's), and `on(kind, cb)` for the gate's notes of one kind. It never
// builds a `response` or `netError`: answering requests is the host's alone (gate-host.js).
//
// `gate` is what createGate (gate-host.js) returns.
export function createApi(gate) {
  const send = (ev) => gate.send(ev);
  return {
    chooseCloud: (provider) => send({ kind: 'chooseCloud', provider }),
    chooseLinux: () => send({ kind: 'chooseLinux' }),
    setSecret: (key, value) => send({ kind: 'setSecret', key, value }),
    setAnswer: (key, value) => send({ kind: 'setAnswer', key, value }),
    setRelease: ({ version, sha256, url, prerelease }) => send({ kind: 'setRelease', version, sha256, url, prerelease }),
    checkToken: () => send({ kind: 'checkToken' }),
    loadCatalog: () => send({ kind: 'loadCatalog' }),
    create: ({ region, size, name }) => send({ kind: 'create', region, size, name }),
    tick: () => send({ kind: 'tick' }),
    deleteServer: () => send({ kind: 'delete' }),
    setLinuxServer: (text) => send({ kind: 'setLinuxServer', text }),
    resume: (serverId, name) => send({ kind: 'resume', serverId, name }),
    sendLinuxAnswers: () => send({ kind: 'sendLinuxAnswers' }),
    // Other provider: the gate answers with a `cloudInit` note, the text to paste
    renderCloudInit: () => send({ kind: 'renderCloudInit' }),
    // the address as the page displayed it, 'a.b.c.d'
    serverShown: (ip) => send({ kind: 'serverShown', ip }),
    sendSigninCode: (text) => {
      send({ kind: 'setSecret', key: 'signinCode', value: text });
      send({ kind: 'sendSigninCode' });
    },
    retry: () => send({ kind: 'retry' }),
    // Backups. Hetzner: the Storage Box (place 'fsn1' | 'hel1'), made once with the secret
    // 'boxPassword' and the answer 'backupSshKey' (the server's ssh key) set first; read or deleted
    // only by the id from its create's answer (an empty id after a lost or failed answer looks it up
    // by name). DigitalOcean: a full-access Spaces key, made once, deleted by the gate's own id.
    // Each answer comes back as a note: on('storageBox' | 'spacesKey', ({ op, status, body }) => …),
    // status 0 for no answer, body the provider's JSON text.
    createStorageBox: ({ name, place }) => send({ kind: 'createStorageBox', name, place }),
    getStorageBox: (id) => send({ kind: 'getStorageBox', id: String(id ?? '') }),
    deleteStorageBox: (id) => send({ kind: 'deleteStorageBox', id: String(id) }),
    createSpacesKey: (name) => send({ kind: 'createSpacesKey', name }),
    deleteSpacesKey: () => send({ kind: 'deleteSpacesKey' }),
    // Check a key the user typed, before Create, in any mode: 'anthropicKey', 'openaiKey',
    // 'ELEVENLABS_API_KEY', 'DEEPSEEK_API_KEY' or 'FIREFLIES_API_KEY', set first with setSecret. The
    // gate sends it to its own service only, one check per key pending, and answers with
    // on('keyChecked', ({ key, status }) => …): the HTTP status only, 0 for no answer.
    checkKey: (key) => send({ kind: 'checkKey', key }),
    // Linux, before an address is set: poll the ntfy.sh topic (32 [0-9a-f]) the machine reports to,
    // one poll pending at a time, no secret in it. The answer: on('relay', ({ status, body }) => …),
    // body the JSON lines as they came (at most 16 KiB). The page checks the message's HMAC, then
    // calls setLinuxServer with the address, as if typed.
    pollRelay: (topic) => send({ kind: 'pollRelay', topic }),
    // The server asks for the "More features" keys a second time, late in the install: every key
    // set by then, once (again after a failure). The answer: on('posted', { op: 'keysLate', status }).
    sendKeysLate: () => send({ kind: 'sendKeysLate' }),
    /** Call `cb(note)` for every gate note of this kind; returns the unsubscribe function. */
    on: (kind, cb) => gate.onOutput((note) => { if (note.kind === kind) cb(note); }),
  };
}
