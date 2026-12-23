// SPDX-License-Identifier: AGPL-3.0-only
(() => {
  document.documentElement.classList.toggle('light', matchMedia('(prefers-color-scheme: light)').matches);
  const el = id => document.getElementById(id);
  const names = { codex: 'Codex', claude: 'Claude', 'codex-key': 'Codex API key', 'claude-key': 'Claude API key' };
  let ticket = location.hash.slice(1);
  history.replaceState(null, '', location.pathname);
  let next, timer, retries = 0;
  function show (message, panel) {
    el('status').textContent = message;
    for (const id of ['options', 'pair', 'confirm']) el(id).hidden = panel !== id;
  }
  function row (mode, state) {
    const key = mode.endsWith('-key');
    const active = state.selected === mode;
    const available = state.ready.includes(mode);
    const connect = mode === 'codex' && !available;
    const button = document.createElement('button');
    button.className = 'button quiet row';
    button.disabled = active || (!available && !connect);
    button.id = mode;
    button.setAttribute('aria-pressed', String(active));
    button.innerHTML = '<span></span><b></b>';
    const label = button.querySelector('span');
    label.textContent = names[mode];
    const hint = document.createElement('small');
    hint.textContent = key ? (mode === 'codex-key' ? 'OpenAI' : 'Anthropic') :
      (mode === 'codex' ? 'ChatGPT' : 'Opus');
    label.append(hint);
    button.querySelector('b').textContent = active ? '✓ Active' : connect ? 'Connect' : available ? 'Use' : 'Missing';
    button.onclick = () => {
      if (connect) return request('connect');
      next = mode;
      el('question').textContent = 'Use ' + names[mode] + ' everywhere?';
      el('billing').textContent = key ? 'All model usage will be billed to this API key.' : 'All model usage will count toward your subscription limits.';
      show(el('status').textContent, 'confirm');
    };
    el(key ? 'keys' : 'subscriptions').append(button);
  }
  function render (state) {
    if (state.error === 'expired') return show('Reopen AI account in Suslik to get a fresh link.');
    if (state.error) return show('Account controls are unavailable. Reopen Connections to refresh.');
    if (state.busy) {
      if (state.code) {
        el('code').textContent = state.code;
        show('Waiting for OpenAI approval…', 'pair');
      } else show(state.busy === 'use' ? 'Switching and checking your account…' : 'Connecting Codex…');
      timer = setTimeout(() => request('status'), 2500);
      return;
    }
    const current = state.selected ? 'Active everywhere · ' + names[state.selected] :
      (state.chat ? 'Chat uses ' + names[state.chat] + '. ' : '') + 'Background tasks have separate settings.';
    const note = state.result === 'connected' ? 'Codex connected. Choose Use to switch. ' :
      state.result === 'failed' ? 'Couldn’t finish. Check server status before retrying. ' : '';
    el('keys').replaceChildren();
    el('subscriptions').replaceChildren();
    for (const mode of Object.keys(names)) row(mode, state);
    show(note + current, 'options');
  }
  async function request (action, mode) {
    clearTimeout(timer);
    if (action !== 'status') show(action === 'connect' ? 'Starting sign-in…' : 'Checking your account…');
    try {
      const response = await fetch(location.pathname, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action, ticket, mode }), signal: AbortSignal.timeout(10000),
      });
      if (!response.ok) throw Error();
      const state = await response.json();
      retries = 0;
      if (action === 'open' && state.ticket) {
        ticket = state.ticket;
        return request('status');
      }
      render(state);
    } catch {
      if (action === 'open' || ++retries > 40) return show('Connection lost. Reopen AI account in Suslik to check the status.');
      show('Reconnecting to Suslik…');
      timer = setTimeout(() => request('status'), 3000);
    }
  }
  el('switch').onclick = () => request('use', next);
  el('cancel').onclick = () => request('status');
  if (ticket) request('open');
  else show('Open AI account from Connections in Suslik.');
})();
