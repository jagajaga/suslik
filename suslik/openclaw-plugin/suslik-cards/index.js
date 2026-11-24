// SPDX-License-Identifier: AGPL-3.0-only

// suslik-cards: the bot's `suslik_card` and `suslik_widget` tools, the Telegram button handler for Suslik's cards, and
// the owner-only gate for the owner's Mac's local tools (before_tool_call).
// All only forward to suslik-gateway's bot listener (internal Docker network); the gateway does the rest
// (suslik/docs/API.md "Interactive cards"). Install: deploy/install-openclaw-plugin.sh.
import fs from 'node:fs';
import { definePluginEntry } from 'openclaw/plugin-sdk/plugin-entry';

const BASE = process.env.SUSLIK_CARDS_URL || 'http://suslik-gateway:8002';
const TOKEN_FILE = process.env.SUSLIK_NOTIFY_TOKEN_FILE || '/home/node/.openclaw/credentials/suslik-notify.token';
/** OpenClaw's names for the relay's tools: `<mcp server>__<tool>` (mcp.servers["suslik-mac"] in openclaw.json). */
const MAC_TOOLS_PREFIX = 'suslik-mac__';

async function post (path, body) {
  const token = fs.readFileSync(TOKEN_FILE, 'utf8').trim();
  const res = await fetch(BASE + path, {
    method: 'POST',
    headers: { 'content-type': 'application/json', authorization: `Bearer ${token}` },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(15_000),
  });
  const j = await res.json().catch(() => ({}));
  return { status: res.status, ...j };
}

const OPTION = {
  type: 'object',
  properties: {
    id: { type: 'string', description: 'Stable id returned in the answer (default o1, o2…).' },
    label: { type: 'string', description: 'Button text, ≤ 64 chars.' },
    description: { type: 'string', description: 'choice only: a second line, ≤ 200 chars.' },
    style: { type: 'string', enum: ['default', 'primary', 'danger'] },
    url: { type: 'string', description: 'buttons only: makes it a link button (https:// or suslik://), not an answer.' },
  },
  required: ['label'],
};

const PARAMETERS = {
  type: 'object',
  additionalProperties: false,
  properties: {
    kind: { type: 'string', enum: ['buttons', 'choice', 'checklist', 'form', 'confirm'], description: 'buttons: 1-8 quick replies (yes/no, a few choices). choice: 2-12 options with descriptions, one picked. checklist: 1-90 items to tick (e.g. emails), answered with the ticked ids. form: 1-8 fields. confirm: an important or destructive action.' },
    title: { type: 'string', description: 'The question, ≤ 120 chars.' },
    text: { type: 'string', description: 'Optional detail under the title, ≤ 600 chars (confirm: say exactly what will happen).' },
    options: { type: 'array', items: OPTION, description: 'buttons / choice.' },
    items: {
      type: 'array',
      description: 'checklist: e.g. one per email.',
      items: {
        type: 'object',
        properties: {
          id: { type: 'string', description: 'Your id for it (e.g. the message id), returned when ticked.' },
          label: { type: 'string', description: 'Main line, e.g. the sender.' },
          detail: { type: 'string', description: 'Second line, e.g. subject — one-line gist.' },
          meta: { type: 'string', description: 'Short right-aligned note, e.g. time.' },
          checked: { type: 'boolean', description: 'Your suggestion: pre-ticked.' },
        },
        required: ['id', 'label'],
      },
    },
    fields: {
      type: 'array',
      description: 'form fields.',
      items: {
        type: 'object',
        properties: {
          id: { type: 'string' },
          type: { type: 'string', enum: ['text', 'number', 'date', 'time', 'datetime', 'toggle'] },
          label: { type: 'string' },
          placeholder: { type: 'string' },
          value: { description: 'Prefilled value: text, number, YYYY-MM-DD, HH:MM, YYYY-MM-DDTHH:MM or true/false.' },
          min: { type: 'number' }, max: { type: 'number' }, step: { type: 'number' },
          required: { type: 'boolean' },
          multiline: { type: 'boolean' },
        },
        required: ['id', 'type', 'label'],
      },
    },
    submit: { type: 'string', description: 'Action button text (choice/checklist/form/confirm): a short verb, e.g. "Archive" (a checklist adds the count: "Archive 12 of 40"), "Book", "Delete 214".' },
    cancel: { type: 'string', description: 'confirm/form: cancel button text.' },
    danger: { type: 'boolean', description: 'confirm: paints the action red.' },
    minSelect: { type: 'integer' },
    maxSelect: { type: 'integer' },
  },
  required: ['kind', 'title'],
};

const DESCRIPTION = 'Show the owner an interactive card under your reply in his Suslik app chat (and its Telegram topic): buttons, a single choice, a checklist, a short form or a confirmation. Call it once, then write your short reply text as usual; the card appears under that reply. His answer comes back later as a new message starting with "[Suslik card answer]" followed by JSON (option / selected ids / form values) — act on it then. Only for Suslik chats; elsewhere it fails and you ask in plain text.';

const WIDGET_PARAMETERS = {
  type: 'object',
  additionalProperties: false,
  properties: {
    title: { type: 'string', description: 'Short name shown on the card, ≤ 80 chars, in the language of the chat.' },
    html: { type: 'string', description: 'One complete self-contained HTML document, ≤ 500 KB: all CSS and JS inline, images as data: URLs.' },
    height: { type: 'integer', description: 'Preferred height in the chat, in dp (120-1200; the app may show less). It scrolls inside. A sudoku is about 520.' },
  },
  required: ['title', 'html'],
};

const WIDGET_DESCRIPTION = `Build a real interactive mini-app that runs right in the owner's Suslik chat, under your reply: a game, calculator, chart, form that computes, simulator, sortable table. Use it instead of ASCII art or plain text whenever he asks for something interactive or visual. Call it once with the whole document, then write one short line as usual; the widget shows under it. Only for chats the Suslik app shows; elsewhere it fails and you answer in text.

It runs in a sandbox with NO network: no fetch, no external scripts, fonts or images; put all data in the document. No localStorage of its own beyond what the app gives; no alert/confirm/prompt, no popups.

Make it good on a phone: fluid width (360 dp and narrower, no fixed widths or horizontal scroll), touch targets ≥ 44 px, no hover-only controls, on-screen controls instead of a keyboard. Dark and light follow the app through CSS variables on :root, so use them for every colour and keep the page background transparent: --bg --surface --card --text --muted --border --accent --accent-fg --ok --warn --danger, and <html class="suslik-dark"> in dark themes; the font is already set.

window.suslik: suslik.save(key, value) and suslik.load(key) keep its state on the phone (strings up to 200 KB in total; objects are stored as JSON, load gives the string back). Save after every change and restore on load: the page is released when it scrolls off screen and comes back from that state, so a game must survive it. localStorage works too and is the same store. suslik.send(text), from a tap on a button such as "Send result to chat", offers text like "I solved it in 4:12" to the owner, who confirms it; it arrives as his message. Links open in the system browser after he confirms.`;

export default definePluginEntry({
  id: 'suslik-cards',
  name: 'Suslik cards',
  description: 'Interactive cards in Suslik chats',
  register (api) {
    api.registerTool((ctx) => ({
      name: 'suslik_card',
      description: DESCRIPTION,
      parameters: PARAMETERS,
      async execute (toolCallId, params) {
        let r;
        try {
          r = await post('/internal/cards', { sessionKey: ctx?.sessionKey || '', toolCallId, card: params });
        } catch (e) {
          r = { status: 503, error: `Suslik is unreachable (${e.message}); ask in plain text instead.` };
        }
        const text = r.ok ? `Card ${r.id} will show under your reply. Now write the reply text; wait for the owner's "[Suslik card answer]".` : `Card not shown: ${r.error || `error ${r.status}`}`;
        return { content: [{ type: 'text', text }], details: r.ok ? { ok: true, id: r.id } : { ok: false, error: r.error || String(r.status) } };
      },
    }), { name: 'suslik_card' });

    api.registerTool((ctx) => ({
      name: 'suslik_widget',
      description: WIDGET_DESCRIPTION,
      parameters: WIDGET_PARAMETERS,
      async execute (toolCallId, params) {
        let r;
        try {
          r = await post('/internal/widgets', { sessionKey: ctx?.sessionKey || '', toolCallId, widget: params });
        } catch (e) {
          r = { status: 503, error: `Suslik is unreachable (${e.message}); say so in plain text.` };
        }
        const text = r.ok ? `Widget ${r.id} will show under your reply in Suslik. Now write one short line; don't describe how to use the widget unless it needs it. Read-only link for elsewhere: ${r.link}` : `Widget not shown: ${r.error || `error ${r.status}`}`;
        return { content: [{ type: 'text', text }], details: r.ok ? { ok: true, id: r.id } : { ok: false, error: r.error || String(r.status) } };
      },
    }), { name: 'suslik_widget' });

    // feature: local_mcp.relay
    // The owner's Mac's local tools (MCP server "suslik-mac", the gateway's relay): each call is claimed with the
    // gateway first, which allows only the owner's own chats (or a session whose requester is the owner) and tells
    // the relay which chat it is for. Anything else is blocked here; the relay also refuses calls nobody claimed.
    api.on('before_tool_call', async (event, ctx) => {
      const name = String(event?.toolName || '');
      if (!name.startsWith(MAC_TOOLS_PREFIX)) return undefined;
      try {
        const r = await post('/internal/mac-tools/claim', {
          sessionKey: ctx?.sessionKey || '', toolName: name, params: event?.params || {}, runId: event?.runId || ctx?.runId || null,
          requester: ctx?.requester ? { channel: ctx.requester.channel, senderIsOwner: ctx.requester.senderIsOwner === true } : null,
        });
        if (r.ok === true) return undefined;
        return { block: true, blockReason: r.reason || r.error || "The owner's Mac tools are not available here." };
      } catch (e) {
        return { block: true, blockReason: `Suslik is unreachable (${e.message}), so the owner's Mac tools cannot be used now.` };
      }
    }, { priority: 100 });

    // Taps on the cards' Telegram copies: callback data "sk:<card>:<op>".
    api.registerInteractiveHandler({
      channel: 'telegram',
      namespace: 'sk',
      async handler (ctx) {
        try {
          const r = await post('/internal/cards/telegram', {
            payload: ctx?.callback?.payload || '',
            senderId: ctx?.senderId || '',
            authorized: ctx?.auth?.isAuthorizedSender === true,
          });
          if (r.text && r.ok === false && ctx?.respond?.reply && r.text !== 'Unknown button') await ctx.respond.reply({ text: r.text }).catch(() => {});
        } catch { /* the gateway is down: the tap is lost, the card stays open */ }
        return { handled: true };
      },
    });
  },
});
