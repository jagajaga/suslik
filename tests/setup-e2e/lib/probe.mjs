// SPDX-License-Identifier: AGPL-3.0-only
// From outside, what a new server answers when setup goes wrong and it cannot be looked into (the
// cloud server has no key of ours): a TLS handshake for each of its two names
// (<prefix>-<ip>.sslip.io and its fallback <prefix>-<ip>.nip.io) and a plain HTTP request. Only outcomes: who issued the certificate,
// an error code, a status. Run 45551631078: a cloud server whose HTTPS failed with "internal
// error" for 20 minutes, which is what Caddy answers when it holds no certificate for the name.
import http from 'node:http';
import tls from 'node:tls';

// The server's first label (<prefix>-<a-b-c-d>, the prefix optional) and its dashed address.
const nameOf = (address) => {
  const m = /^https:\/\/((?:[a-z0-9]{4,16}-)?(\d+-\d+-\d+-\d+))\.(?:sslip|nip)\.io/.exec(address);
  return m ? {label: m[1], dashed: m[2]} : null;
};

function handshake(ip, servername, timeoutMs) {
  return new Promise((resolve) => {
    const socket = tls.connect({host: ip, port: 443, servername, rejectUnauthorized: false, timeout: timeoutMs});
    const done = (text) => { socket.destroy(); resolve(text); };
    socket.once('secureConnect', () => {
      const cert = socket.getPeerCertificate();
      const issuer = cert?.issuer?.O ?? cert?.issuer?.CN ?? '?';
      const valid = socket.authorized ? 'trusted' : `not trusted (${socket.authorizationError})`;
      done(`certificate from ${issuer}, ${valid}, valid to ${cert?.valid_to ?? '?'}`);
    });
    socket.once('timeout', () => done('no answer'));
    socket.once('error', (e) => done(`error ${e.code ?? e.message}`));
  });
}

function plain(ip, timeoutMs) {
  return new Promise((resolve) => {
    const req = http.get({host: ip, port: 80, path: '/', timeout: timeoutMs}, (res) => {
      res.resume();
      resolve(`HTTP ${res.statusCode}${res.headers.server ? ` (server ${res.headers.server})` : ''}`);
    });
    req.once('timeout', () => { req.destroy(); resolve('no answer'); });
    req.once('error', (e) => resolve(`error ${e.code ?? e.message}`));
  });
}

export async function probeServer(address, {timeoutMs = 10_000} = {}) {
  const name = nameOf(address);
  if (!name) return ['probe: no address to probe'];
  const ip = name.dashed.replaceAll('-', '.');
  return [
    `probe: https, name <name>.sslip.io: ${await handshake(ip, `${name.label}.sslip.io`, timeoutMs)}`,
    `probe: https, name <name>.nip.io: ${await handshake(ip, `${name.label}.nip.io`, timeoutMs)}`,
    `probe: http port 80: ${await plain(ip, timeoutMs)}`,
  ];
}
