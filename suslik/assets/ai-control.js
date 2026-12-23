// SPDX-License-Identifier: AGPL-3.0-only
(() => {
  document.documentElement.classList.toggle('light', matchMedia('(prefers-color-scheme: light)').matches);
  const el = id => document.getElementById(id);
  const names = { codex: 'Codex', claude: 'Claude', 'codex-key': 'Codex API key', 'claude-key': 'Claude API key' };
  let ticket = location.hash.slice(1);
  history.replaceState(null, '', location.pathname);
  let next, timer, lastAccounts, switching, retries = 0;
  function show (message, panel) {
    if (panel !== 'pair') el('code').textContent = '';
    if (el('status').textContent !== message) el('status').textContent = message;
    for (const id of ['options', 'pair', 'confirm', 'circle']) el(id).hidden = panel !== id;
  }
  function choose (state, value) {
    const labels = {
      claude: 'My Claude subscription',
      codex: 'My ChatGPT subscription',
      'claude-key': 'An Anthropic API key',
      'codex-key': 'An OpenAI API key',
    };
    const pending = state.busy === 'use';
    const current = state.selected || state.chat;
    const options = Object.keys(labels).map(id => ({
      id, label: labels[id], testid: 'ai-choice-' + id,
      hint: id.endsWith('-key') ? 'Pay for ' + (id === 'claude-key' ? 'Claude' : 'OpenAI') + ' usage separately.' :
        (id === 'codex' ? 'Use Codex with your ChatGPT plan.' : 'Use Opus with your Claude plan.'),
      tag: state.target === id ? 'Switching…' : state.selected === id ? 'In use' :
        current === id ? 'Used for chats' : !pending && state.ready.includes(id) ? 'Connected' : undefined,
    }));
    el('choices').replaceChildren(renderChoices({
      label: 'Your AI', options, value, onPick: id => choose(state, id),
    }));
    for (const [index, row] of el('choices').querySelectorAll('[role=radio]').entries()) {
      row.disabled = pending;
      const id = options[index].id;
      if (current === id && state.target !== id) row.setAttribute('aria-current', 'true');
      if (state.target === id) row.setAttribute('aria-busy', 'true');
    }
    el('continue').hidden = pending || (!!value && value === state.selected);
    el('edit-circle').hidden = pending || !state.circle;
    if (pending) {
      el('continue').disabled = true;
      el('hint').textContent = '';
      return;
    }
    const connect = value === 'codex' && !state.ready.includes(value);
    const missing = value && !connect && !state.ready.includes(value);
    const button = el('continue');
    button.disabled = !value || state.selected === value || !!missing;
    button.textContent = connect ? 'Connect Codex' : 'Continue';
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
  function editCircle (state) {
    const rule = state.circle;
    const order = [...rule.order];
    if (!order.length && state.selected) order.push(state.selected);
    show('One switch changes the account everywhere.', 'circle');
    const action = (label, text, click) => {
      const node = document.createElement('button');
      node.className = 'button quiet';
      node.textContent = text;
      node.setAttribute('aria-label', label);
      node.onclick = click;
      return node;
    };
    function draw () {
      const enabled = el('enabled').checked;
      const paid = order.some(mode => mode.endsWith('-key'));
      el('paid-option').hidden = !paid;
      const hint = !state.selected ? 'Choose an account for all tasks before enabling automatic switching.' :
        !order.includes(state.selected) ? 'Include the active account in the circle.' :
          order.length < 2 ? 'Add at least two connected accounts.' :
            order.some(mode => !state.ready.includes(mode)) ? 'Remove or reconnect unavailable accounts.' :
              !el('limits').checked && !el('outages').checked ? 'Select at least one rule.' :
                paid && !el('paid').checked ? 'Allow API charges or remove the API keys.' : '';
      el('circle-note').textContent = hint || 'If no account is available, Suslik stays on the current one.';
      el('save-circle').disabled = !!hint && enabled;
      el('order').replaceChildren();
      order.forEach((mode, index) => {
        const row = document.createElement('div');
        const name = document.createElement('span');
        name.textContent = (index + 1) + '. ' + names[mode] + (state.selected === mode ? ' · Active' : !state.ready.includes(mode) ? ' · Offline' : '');
        row.append(name);
        if (index) row.append(action('Move ' + names[mode] + ' up', '↑', () => {
          order.splice(index - 1, 0, order.splice(index, 1)[0]);
          draw();
        }));
        row.append(action('Remove ' + names[mode], '−', () => {
          order.splice(index, 1);
          draw();
        }));
        el('order').append(row);
      });
      el('available').replaceChildren();
      for (const mode of state.ready.filter(id => !order.includes(id))) {
        el('available').append(action('Add ' + names[mode], '+ ' + names[mode], () => {
          order.push(mode);
          if (mode.endsWith('-key')) el('paid').checked = false;
          draw();
        }));
      }
    }
    for (const id of ['enabled', 'limits', 'outages', 'paid']) {
      el(id).checked = rule[id];
      el(id).onchange = draw;
    }
    el('save-circle').onclick = () => request('circle', undefined, {
      order, enabled: el('enabled').checked, limits: el('limits').checked,
      outages: el('outages').checked, paid: el('paid').checked && !el('paid-option').hidden,
    });
    el('close-circle').onclick = () => render(state);
    draw();
    el('enabled').focus();
  }
  function progress (state) {
    const accounts = state.ready ? state : lastAccounts || { ready: [] };
    const target = state.target || switching?.target;
    const label = target ? 'Switching to ' + names[target] : 'Switching accounts';
    if (!switching || switching.target !== target ||
        (state.ready && (switching.selected !== state.selected || switching.chat !== state.chat))) {
      switching = { ...accounts, busy: 'use', target };
      choose(switching, accounts.selected || accounts.chat);
    }
    show(label + '… You can close this page while Suslik finishes.', 'options');
  }
  function render (state) {
    if (state.error === 'expired') return show('Reopen AI account in Suslik to get a fresh link.');
    if (state.error) return show('Account controls are unavailable. Reopen Connections to refresh.');
    if (state.busy) {
      if (state.code) {
        // Leave selection and copy feedback intact across status polls.
        if (el('code').textContent !== state.code) {
          el('code').textContent = state.code;
          el('copy-code').textContent = 'Copy code';
        }
        show('Waiting for OpenAI approval…', 'pair');
      } else if (state.busy === 'use') progress(state);
      else show('Connecting Codex…');
      timer = setTimeout(() => request('status'), 2500);
      return;
    }
    switching = null;
    lastAccounts = state;
    if (state.circle) {
      const rule = state.circle;
      const on = rule.enabled ? (rule.order.includes(state.selected) ? 'On' : 'Paused') : 'Off';
      el('edit-circle').textContent = 'Switch circle · ' + on;
      el('edit-circle').onclick = () => editCircle(state);
    }
    const current = state.selected ? 'Active everywhere · ' + names[state.selected] :
      (state.chat ? 'Chat uses ' + names[state.chat] + '. ' : '') + 'Background tasks have separate settings.';
    const note = state.result === 'saved' ? 'Circle saved. ' : state.result === 'connected' ? 'Codex connected. Continue to switch. ' :
      state.result === 'failed' ? 'Couldn’t finish. Check server status before retrying. ' : '';
    choose(state, state.result === 'connected' ? 'codex' : state.selected || state.chat);
    show(note + current, 'options');
  }
  async function request (action, mode, circle) {
    clearTimeout(timer);
    if (action === 'use') progress({ target: mode });
    else if (action !== 'status') show(action === 'connect' ? 'Starting sign-in…' : 'Checking your account…');
    try {
      const response = await fetch(location.pathname, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action, ticket, mode, circle }), signal: AbortSignal.timeout(10000),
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
      if (switching) show('Reconnecting to check the switch… You can close this page.', 'options');
      else show('Reconnecting to Suslik…');
      timer = setTimeout(() => request('status'), 3000);
    }
  }
  el('copy-code').onclick = async () => {
    const node = el('code');
    const code = node.textContent;
    if (!code || el('pair').hidden) return;
    let copied = false;
    try {
      await navigator.clipboard.writeText(code);
      copied = true;
    } catch {
      if (node.textContent !== code) return;
      window.getSelection()?.selectAllChildren(node);
      try { copied = document.execCommand('copy'); } catch {}
    }
    if (node.textContent === code) el('copy-code').textContent = copied ? 'Copied' : 'Code selected. Use Copy';
  };
  el('switch').onclick = () => request('use', next);
  el('cancel').onclick = () => request('status');
  if (ticket) request('open');
  else show('Open AI account from Connections in Suslik.');
})();
