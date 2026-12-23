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
  function choose (state, value) {
    const labels = {
      claude: 'My Claude subscription',
      codex: 'My ChatGPT subscription',
      'claude-key': 'An Anthropic API key',
      'codex-key': 'An OpenAI API key',
    };
    const options = Object.keys(labels).map(id => ({
      id, label: labels[id], testid: 'ai-choice-' + id,
      hint: id.endsWith('-key') ? 'Pay for ' + (id === 'claude-key' ? 'Claude' : 'OpenAI') + ' usage separately.' :
        (id === 'codex' ? 'Use Codex with your ChatGPT plan.' : 'Use Opus with your Claude plan.'),
      tag: state.selected === id ? 'Active' : state.ready.includes(id) ? 'Connected' : undefined,
    }));
    el('choices').replaceChildren(renderChoices({
      label: 'Your AI', options, value, onPick: id => choose(state, id),
    }));
    const connect = value === 'codex' && !state.ready.includes(value);
    const missing = value && !connect && !state.ready.includes(value);
    const button = el('continue');
    button.disabled = !value || state.selected === value || !!missing;
    button.textContent = connect ? 'Connect Codex' : state.selected && state.selected === value ? 'Active everywhere' : 'Continue';
    el('hint').textContent = missing ? (value.endsWith('-key') ? 'Add this key in Suslik’s Secrets settings first.' :
      'Connect Claude on your server first.') : connect ? 'Sign in once. You can decide when to switch.' : '';
    button.onclick = () => {
      if (connect) return request('connect');
      next = value;
      el('question').textContent = 'Use ' + names[value] + ' everywhere?';
      el('billing').textContent = value.endsWith('-key') ? 'All model usage will be billed to this API key.' : 'All model usage will count toward your subscription limits.';
      show(el('status').textContent, 'confirm');
    };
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
    const note = state.result === 'connected' ? 'Codex connected. Continue to switch. ' :
      state.result === 'failed' ? 'Couldn’t finish. Check server status before retrying. ' : '';
    choose(state, state.result === 'connected' ? 'codex' : state.selected || state.chat);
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
