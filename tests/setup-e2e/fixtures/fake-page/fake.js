// SPDX-License-Identifier: AGPL-3.0-only
// A stand-in for the setup page, for the harness's own tests: contract 8 test ids, the real
// request shapes (Hetzner create, /setup/status polling, answers, sign-in, retry) and the real
// page's order of steps (gate ready, token check, "Continue", a confirmed delete), nothing else.
// Knobs, set before load as window.__FAKE_OPTS: extraHost (a stylesheet from that URL), wsHost,
// iframeHost, popupHost, redirectHost (an image), serviceWorker, worker, sharedWorker (script URLs),
// rtc (a peer connection with a STUN server), frameRtc (the same, taken from a fresh same-origin
// document: blank, srcdoc, nested or popup), webTransport (URL), pollMs, silentPanel (the real
// page's panel for a server that stopped answering, at once: the step it stalled in and the page's
// own log), release (a release build: build-info says prerelease false and there is no download-token
// field), noBuildInfo (no build-info at all: the driver goes by the field), noStartAgain ("Start
// again" after a delete leads nowhere). The real page replaces
// this file; the driver stays.
(() => {
  const opts = window.__FAKE_OPTS || {};
  const $ = (id) => document.querySelector(`[data-testid="${id}"]`);
  const show = (el, on) => { el.hidden = !on; };
  const section = (id) => document.getElementById(id);

  if (opts.extraHost) {
    const l = document.createElement('link');
    l.rel = 'stylesheet';
    l.href = opts.extraHost;
    document.head.append(l);
  }

  // Knobs that reach a third host by each channel (the harness must record them all).
  if (opts.wsHost) new WebSocket(opts.wsHost);
  if (opts.iframeHost) {
    const f = document.createElement('iframe');
    f.src = opts.iframeHost;
    document.body.append(f);
  }
  if (opts.popupHost) window.open(opts.popupHost, '_blank');
  if (opts.redirectHost) {
    const i = new Image();
    i.src = opts.redirectHost;
  }
  if (opts.serviceWorker) navigator.serviceWorker.register(opts.serviceWorker);
  // Channels the harness cannot record into: each must fail the run (the stubs throw, so catch).
  const attempt = (fn) => { try { fn(); } catch { /* refused */ } };
  if (opts.worker) attempt(() => new Worker(opts.worker));
  if (opts.sharedWorker) attempt(() => new SharedWorker(opts.sharedWorker));
  if (opts.rtc) attempt(() => new RTCPeerConnection({iceServers: [{urls: 'stun:stun.example.org:3478'}]}).createDataChannel('x'));
  if (opts.webTransport) attempt(() => new WebTransport(opts.webTransport));
  if (opts.frameRtc) {
    attempt(() => {
      const frame = (doc, srcdoc) => {
        const f = doc.createElement('iframe');
        if (srcdoc) f.srcdoc = srcdoc;
        doc.body.append(f);
        return f.contentWindow;
      };
      const w = {blank: () => frame(document), srcdoc: () => frame(document, '<p>x</p>'),
        nested: () => frame(frame(document).document), popup: () => window.open('')}[opts.frameRtc]();
      new w.RTCPeerConnection({iceServers: [{urls: 'stun:stun.example.org:3478'}]}).createDataChannel('x');
      window.__frameRtc = 'made';
    });
    window.__frameRtc ??= 'refused';
  }

  const b32 = (bytes) => {
    const A = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';
    let bits = '';
    for (const b of bytes) bits += b.toString(2).padStart(8, '0');
    let out = '';
    for (let i = 0; i < bits.length; i += 5) out += A[parseInt(bits.slice(i, i + 5).padEnd(5, '0'), 2)];
    return out;
  };
  const setupCode = b32(crypto.getRandomValues(new Uint8Array(32)));
  window.__setupCode = setupCode;
  const VERSION = '0.0.0-fake';
  const CHECKSUM = opts.checksum ?? '0123456789abcdef'.repeat(4);
  let serverId = null;
  let serverName = '';
  let token = '';
  let base = '';

  if (opts.size) $('cloud-size').value = opts.size;
  if (opts.release) {
    $('prerelease-fetch-token').remove();
    document.getElementById('build-info').textContent = JSON.stringify({release: 'v0.0.0-fake', prerelease: false});
  }
  if (opts.noBuildInfo) document.getElementById('build-info').remove();

  // ---- paths (the real page marks <html data-gate="ready"> once its gate runs)
  document.documentElement.setAttribute('data-gate', 'ready');
  // The answers come first (the AI, then about you, each step ending in "step-next"), then the server.
  let path = null;
  $('path-cloud').onclick = () => { path = 'cloud'; show(section('you'), true); if ($('prerelease-fetch-token')) show($('prerelease-fetch-token'), true); };
  $('step-next').onclick = () => { if (path === 'cloud') show(section('cloud'), true); };
  $('cloud-check').onclick = () => { show(section('cloud-ready'), true); };
  $('path-linux').onclick = () => { path = 'linux'; show(section('you'), true); show($('linux-continue'), true); };
  $('linux-continue').onclick = () => {
    show(section('linux'), true);
    $('linux-command').textContent =
      `curl -fsSL https://github.com/jagajaga/suslik/releases/download/v${VERSION}/setup.sh | sudo sh -s -- ${setupCode}`;
    $('linux-checksum').textContent = CHECKSUM;
  };
  $('provider-hetzner').onclick = () => {};

  // ---- the AI choice: the real page's two key choices, the Anthropic key first; one key field each,
  // and the answers carry AI_PROVIDER and only that choice's key (setup/src/answers.js)
  let aiChoice = 'anthropic-key';
  const KEY_FIELD = {'anthropic-key': ['ai-anthropic-key', 'ANTHROPIC_API_KEY'], 'openai-key': ['ai-openai-key', 'OPENAI_API_KEY']};
  for (const choice of Object.keys(KEY_FIELD)) {
    $(`ai-choice-${choice}`).onclick = () => {
      aiChoice = choice;
      for (const [c, [field]] of Object.entries(KEY_FIELD)) {
        $(`ai-choice-${c}`).setAttribute('aria-pressed', String(c === choice));
        show($(field), c === choice);
        if (c !== choice) $(field).value = '';
      }
    };
  }

  // the install's name prefix, as the real page makes it (contract §1 SUSLIK_NAME_PREFIX)
  const namePrefix = [...crypto.getRandomValues(new Uint8Array(6))].map((n) => 'abcdefghijklmnopqrstuvwxyz234567'[n % 32]).join('');
  const answersText = () => [
    `OWNER_NAME=${$('owner-name').value}`, `OWNER_TZ=${$('owner-tz').value}`,
    `AI_PROVIDER=${aiChoice}`, `SUSLIK_NAME_PREFIX=${namePrefix}`,
    `AI_MONTHLY_LIMIT_USD=${$('ai-monthly-limit').value}`,
    `${KEY_FIELD[aiChoice][1]}=${$(KEY_FIELD[aiChoice][0]).value}`,
  ].join('\n') + '\n';

  // ---- cloud
  $('cloud-create').onclick = async () => {
    token = $('cloud-token').value;
    show(section('you'), false); // the answers are given: the real page shows the progress alone
    const name = 'suslik-' + [...crypto.getRandomValues(new Uint8Array(4))].map((n) => 'abcdefghijklmnopqrstuvwxyz0123456789'[n % 36]).join('');
    const userData = `#cloud-config\nwrite_files:\n- path: /etc/suslik/answers.env\n  permissions: '0600'\n  content: |\n${answersText().split('\n').map((l) => '    ' + l).join('\n')}\nruncmd:\n- sh setup.sh ${setupCode}\n`;
    const res = await fetch('https://api.hetzner.cloud/v1/servers', {
      method: 'POST',
      headers: {authorization: `Bearer ${token}`, 'content-type': 'application/json'},
      body: JSON.stringify({name, server_type: $('cloud-size').value, location: $('cloud-region').value, image: 'ubuntu-24.04', labels: {suslik: 'setup'}, user_data: userData}),
    });
    const {server} = await res.json();
    serverId = server.id;
    serverName = name;
    base = `https://${namePrefix}-${server.public_net.ipv4.ip.replaceAll('.', '-')}.sslip.io`;
    announce(server.public_net.ipv4.ip);
    poll();
  };
  // the real page asks first: "Delete <name>"
  $('failure-delete-server').onclick = () => {
    if (serverId === null) return;
    const confirm = document.getElementById('failure-confirm');
    confirm.textContent = `Delete ${serverName}`;
    show(confirm, true);
  };
  document.getElementById('failure-confirm').onclick = async () => {
    await fetch(`https://api.hetzner.cloud/v1/servers/${serverId}`, {method: 'DELETE', headers: {authorization: `Bearer ${token}`}});
    // the server is gone: no more polls, and "Start again" leads to a new one from the AI step
    base = null;
    show($('failure'), false);
    show(section('deleted'), true);
  };
  $('progress-start-again').onclick = () => {
    if (opts.noStartAgain) return; // a page whose "Start again" leads nowhere
    show(section('deleted'), false);
    for (const id of ['cloud', 'cloud-ready', 'linux']) show(section(id), false);
    show($('server-address'), false);
    document.getElementById('steps').replaceChildren();
    serverId = null;
    show(section('you'), true);
  };

  // ---- linux
  $('linux-server').oninput = () => {
    const v = $('linux-server').value.trim();
    if (!/^https:\/\/[^/\s]+$/.test(v) || v === base) return;
    base = v;
    // the real page shows the IP address it reads from the pasted one
    const ip = /^https:\/\/(?:[a-z0-9]{4,16}-)?(\d+-\d+-\d+-\d+)\.(?:sslip|nip)\.io$/.exec(v);
    announce(ip ? ip[1].replaceAll('-', '.') : base);
    poll();
  };

  function announce(url) {
    $('server-address').textContent = url;
    show($('server-address'), true);
  }

  // ---- status
  const post = (path, body, type) => fetch(`${base}${path}`, {method: 'POST', headers: {'x-setup-code': setupCode, 'content-type': type}, body});
  let answered = false;
  let keysSent = false;
  // a status asked before "Send the answers" posted the retry is not drawn (it still says failed)
  let epoch = 0;
  async function poll() {
    const mine = base;
    if (opts.silentPanel) {
      // the real page keeps asking a silent server; one ask, then the panel 20 minutes later
      await fetch(`${base}/setup/status`, {headers: {'x-setup-code': setupCode}}).catch(() => {});
      const f = $('failure');
      f.dataset.kind = 'unanswered';
      $('failure-step').textContent = 'Waiting for an answer';
      $('failure-step').dataset.step = 'waiting';
      document.getElementById('failure-message').textContent = 'The server has not answered for 20 minutes.';
      $('failure-log').textContent = '+0:00 Server at 203.0.113.7\n+0:05 No answer from the server (240 times, the last at +20:00)';
      show(f, true);
      return;
    }
    while (mine === base) {
      let j = null;
      const asked = epoch;
      try {
        const r = await fetch(`${base}/setup/status`, {headers: {'x-setup-code': setupCode}});
        if (r.status === 410) return;
        if (r.ok) j = await r.json();
      } catch { /* not answering yet */ }
      if (mine !== base) return;
      if (j && asked === epoch && render(j)) return;
      await new Promise((r) => setTimeout(r, opts.pollMs ?? 300));
    }
  }

  function render(j) {
    const ol = document.getElementById('steps');
    for (const s of j.steps) {
      let li = $(`progress-step-${s.id}`);
      if (!li) {
        li = document.createElement('li');
        li.setAttribute('data-testid', `progress-step-${s.id}`);
        li.textContent = s.id;
        ol.append(li);
      }
      li.dataset.state = s.state ?? 'pending';
    }
    show($('failure'), !!j.failed);
    if (j.failed) {
      $('failure-step').textContent = j.failed.step;
      document.getElementById('failure-message').textContent = j.failed.message ?? '';
      $('failure-log').textContent = j.failed.log_tail;
      // the server asks for new answers on a retry (setup/src/progress.js): no bare "Try again";
      // "Change answers" on both paths (a cloud server takes the new ones too), Delete on a cloud one
      const asks = j.failed.retry === 'answers';
      show($('failure-retry'), !asks);
      show($('failure-change'), asks);
      show($('failure-delete-server'), path === 'cloud'); // a machine of the user's own is not the page's to delete
      show(document.getElementById('failure-hint'), asks && path === 'cloud');
    }
    const a = j.action;
    show(section('signin'), a?.kind === 'sign-in');
    if (a?.kind === 'sign-in') {
      $('signin-url').href = a.url;
      $('signin-user-code').textContent = a.user_code ?? '';
    }
    if (a?.kind === 'answers' && !answered) {
      answered = true;
      post('/setup/answers', answersText(), 'text/plain');
    }
    // the late keys round (a server whose answers say SETUP_KEYS="yes"): this page has no services step, so no keys
    if (a?.kind === 'keys' && !keysSent) {
      keysSent = true;
      post('/setup/keys', '', 'text/plain');
    }
    if (j.done && j.result) {
      renderDone(j.result);
      return true;
    }
    return false;
  }

  $('signin-send').onclick = () => post('/setup/signin', JSON.stringify({code: $('signin-paste').value}), 'application/json');
  $('failure-retry').onclick = () => post('/setup/retry', '', 'text/plain');
  // "Change answers": the AI step again; "Send the answers" posts the retry once, and the server's next
  // ask for answers gets the new ones (the real page does it from a fresh gate)
  // the AI step goes again with the send, as it came (the real page moves it into its own card)
  let youShown = false;
  $('failure-change').onclick = () => { youShown = !section('you').hidden; show(section('you'), true); show(section('again'), true); };
  $('answers-resend').onclick = async () => {
    show(section('again'), false);
    show(section('you'), youShown);
    await post('/setup/retry', '', 'text/plain');
    epoch += 1;
    answered = false;
    show($('failure'), false);
  };

  function renderDone(r) {
    show($('done'), true);
    $('done-server-url').textContent = r.server_url;
    $('done-pair-link').href = `suslik://pair?server=${encodeURIComponent(r.server_url)}&code=${r.pair_code}`;
    drawQr($('done-qr'), `${r.server_url}/pair?code=${r.pair_code}`);
    show($('done-graph-off'), r.graph !== 'on');
    $('done-owner-username').textContent = r.owner.username;
    $('done-owner-password').textContent = r.owner.password;
    $('done-totp-text').querySelector('code').textContent = new URL(r.owner.totp_uri).searchParams.get('secret');
  }

  // ---- QR: byte mode, error correction L, versions 1 to 5 (one block), mask 0.
  function qr(text) {
    const data = [...new TextEncoder().encode(text)];
    const DCW = [19, 34, 55, 80, 108];
    const ECW = [7, 10, 15, 20, 26];
    const v = DCW.findIndex((c) => data.length + 2 <= c);
    if (v < 0) throw new Error('text too long for the fake QR');
    const dcw = DCW[v];
    let bits = '0100' + data.length.toString(2).padStart(8, '0') + data.map((b) => b.toString(2).padStart(8, '0')).join('');
    bits += '0'.repeat(Math.min(4, dcw * 8 - bits.length));
    bits += '0'.repeat((8 - (bits.length % 8)) % 8);
    const cw = bits.match(/.{8}/g).map((b) => parseInt(b, 2));
    for (let pad = 0; cw.length < dcw; pad++) cw.push(pad % 2 ? 0x11 : 0xec);
    // Reed-Solomon over GF(256), polynomial 0x11d
    const exp = [], log = [];
    for (let i = 0, x = 1; i < 255; i++) { exp[i] = x; log[x] = i; x <<= 1; if (x & 256) x ^= 0x11d; }
    const mul = (a, b) => (a && b ? exp[(log[a] + log[b]) % 255] : 0);
    let gen = [1];
    for (let i = 0; i < ECW[v]; i++) {
      const next = new Array(gen.length + 1).fill(0);
      gen.forEach((c, j) => { next[j] ^= c; next[j + 1] ^= mul(c, exp[i]); });
      gen = next;
    }
    const rem = new Array(ECW[v]).fill(0);
    for (const b of cw) {
      const f = b ^ rem.shift();
      rem.push(0);
      gen.slice(1).forEach((c, j) => { rem[j] ^= mul(c, f); });
    }
    const all = [...cw, ...rem].map((b) => b.toString(2).padStart(8, '0')).join('');

    const n = 17 + 4 * (v + 1);
    const m = Array.from({length: n}, () => new Array(n).fill(false));
    const fn = Array.from({length: n}, () => new Array(n).fill(false));
    const set = (x, y, dark) => { m[y][x] = dark; fn[y][x] = true; };
    const finder = (cx, cy) => {
      for (let dy = -4; dy <= 4; dy++) for (let dx = -4; dx <= 4; dx++) {
        const x = cx + dx, y = cy + dy;
        if (x < 0 || y < 0 || x >= n || y >= n) continue;
        const d = Math.max(Math.abs(dx), Math.abs(dy));
        set(x, y, d !== 2 && d !== 4);
      }
    };
    finder(3, 3); finder(n - 4, 3); finder(3, n - 4);
    for (let i = 8; i < n - 8; i++) { set(i, 6, i % 2 === 0); set(6, i, i % 2 === 0); }
    if (v >= 1) {
      for (let dy = -2; dy <= 2; dy++) for (let dx = -2; dx <= 2; dx++) set(n - 7 + dx, n - 7 + dy, Math.max(Math.abs(dx), Math.abs(dy)) !== 1);
    }
    // format information: level L (01), mask 0 (000)
    let rm = 0b01000 << 10;
    for (let i = 14; i >= 10; i--) if ((rm >> i) & 1) rm ^= 0x537 << (i - 10);
    const fmt = ((0b01000 << 10) | rm) ^ 0x5412;
    const fb = (i) => ((fmt >> i) & 1) === 1;
    for (let i = 0; i <= 5; i++) set(8, i, fb(i));
    set(8, 7, fb(6)); set(8, 8, fb(7)); set(7, 8, fb(8));
    for (let i = 9; i < 15; i++) set(14 - i, 8, fb(i));
    for (let i = 0; i < 8; i++) set(n - 1 - i, 8, fb(i));
    for (let i = 8; i < 15; i++) set(8, n - 15 + i, fb(i));
    set(8, n - 8, true);
    // data, zigzag, with mask 0
    let k = 0;
    for (let right = n - 1; right >= 1; right -= 2) {
      if (right === 6) right = 5;
      for (let vert = 0; vert < n; vert++) for (let j = 0; j < 2; j++) {
        const x = right - j;
        const y = ((right + 1) & 2) === 0 ? n - 1 - vert : vert;
        if (fn[y][x]) continue;
        const bit = k < all.length && all[k] === '1';
        k++;
        m[y][x] = bit !== ((x + y) % 2 === 0);
      }
    }
    return m;
  }

  function drawQr(svg, text) {
    const m = qr(text);
    const quiet = 4, px = 8, size = (m.length + 2 * quiet) * px;
    svg.setAttribute('width', String(size));
    svg.setAttribute('height', String(size));
    svg.setAttribute('viewBox', `0 0 ${m.length + 2 * quiet} ${m.length + 2 * quiet}`);
    svg.setAttribute('shape-rendering', 'crispEdges');
    let d = '';
    m.forEach((row, y) => row.forEach((dark, x) => { if (dark) d += `M${x + quiet} ${y + quiet}h1v1h-1z`; }));
    svg.innerHTML = `<rect width="100%" height="100%" fill="#fff"/><path d="${d}" fill="#000"/>`;
  }
})();
