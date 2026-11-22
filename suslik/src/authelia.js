// SPDX-License-Identifier: AGPL-3.0-only

// Owner sign-in through the running Authelia (an auth-gateway stack next to this service).
//
// The gateway replays what the Authelia portal does, server-side over the internal docker
// network: first factor (username + password) -> session cookie -> TOTP second factor ->
// read back the session state, then logs the throwaway session out. Authelia's own
// regulation (ban after repeated failures) applies to these attempts as usual.
// Credentials are passed through and never logged.

export class AutheliaError extends Error {
  constructor (status, message) {
    super(message);
    this.status = status;
  }
}

function cookieFrom (res, name) {
  const all = typeof res.headers.getSetCookie === 'function' ? res.headers.getSetCookie() : [res.headers.get('set-cookie') || ''];
  for (const c of all) {
    const m = new RegExp(`(?:^|,\\s*)${name}=([^;]+)`).exec(c);
    if (m) return m[1];
  }
  return null;
}

/**
 * @param url Authelia base including its path prefix, e.g. http://authelia:9091/authelia
 * @param host public host the session cookie belongs to (e.g. suslik.example.com)
 */
export class AutheliaClient {
  constructor ({ url, host, cookieName = 'authelia_session', fetchImpl = fetch, timeoutMs = 15_000 }) {
    this.url = url.replace(/\/$/, '');
    this.host = host;
    this.cookieName = cookieName;
    this.fetch = fetchImpl;
    this.timeoutMs = timeoutMs;
  }

  headers (clientIp, cookie) {
    const h = {
      'content-type': 'application/json',
      accept: 'application/json',
      host: this.host,
      'x-forwarded-host': this.host,
      'x-forwarded-proto': 'https',
      'x-original-url': `https://${this.host}/`,
      'user-agent': 'suslik-gateway',
    };
    if (clientIp) h['x-forwarded-for'] = clientIp;
    if (cookie) h.cookie = `${this.cookieName}=${cookie}`;
    return h;
  }

  async call (method, path, { body, clientIp, cookie } = {}) {
    let res;
    try {
      res = await this.fetch(this.url + path, {
        method, headers: this.headers(clientIp, cookie), body: body ? JSON.stringify(body) : undefined,
        signal: AbortSignal.timeout(this.timeoutMs), redirect: 'manual',
      });
    } catch (e) {
      throw new AutheliaError(502, 'Sign-in service is unreachable');
    }
    let json = {};
    try { json = await res.json(); } catch { /* empty */ }
    return { res, json };
  }

  /** Returns the verified username, or throws AutheliaError (401 wrong credentials, 502 unreachable). */
  async verify ({ username, password, totp, clientIp }) {
    const first = await this.call('POST', '/api/firstfactor', {
      body: { username, password, keepMeLoggedIn: false }, clientIp,
    });
    if (first.res.status >= 500) throw new AutheliaError(502, 'Sign-in service failed');
    const cookie = cookieFrom(first.res, this.cookieName);
    if (first.res.status !== 200 || first.json.status !== 'OK' || !cookie) {
      throw new AutheliaError(401, 'Wrong username, password or code');
    }
    try {
      const second = await this.call('POST', '/api/secondfactor/totp', { body: { token: String(totp || '') }, clientIp, cookie });
      if (second.res.status >= 500) throw new AutheliaError(502, 'Sign-in service failed');
      const cookie2 = cookieFrom(second.res, this.cookieName) || cookie;
      if (second.res.status !== 200 || second.json.status !== 'OK') {
        throw new AutheliaError(401, 'Wrong username, password or code');
      }
      const state = await this.call('GET', '/api/state', { clientIp, cookie: cookie2 });
      const data = state.json.data || {};
      if (state.res.status !== 200 || data.authentication_level !== 2 || !data.username) {
        throw new AutheliaError(401, 'Wrong username, password or code');
      }
      return data.username;
    } finally {
      // The session was only a means to check the factors; drop it.
      await this.call('POST', '/api/logout', { body: {}, clientIp, cookie }).catch(() => {});
    }
  }
}
