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
    /** Call `cb(note)` for every gate note of this kind; returns the unsubscribe function. */
    on: (kind, cb) => gate.onOutput((note) => { if (note.kind === kind) cb(note); }),
  };
}
