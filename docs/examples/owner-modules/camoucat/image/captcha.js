// SPDX-License-Identifier: AGPL-3.0-only
// The solve_captcha tool: CaptchaKraken (github.com/CaptchaKraken/CaptchaKraken) on the tab a session is on.
// Camoucat's server keeps its sessions to itself, so this follows which tab each one is on, by the same rules.
import { AsyncLocalStorage } from 'node:async_hooks';
import { readFileSync } from 'node:fs';

const opening = new AsyncLocalStorage();

/** For the launcher: the browser just launched belongs to the session_open call in progress. */
export function launched (browser) {
  const call = opening.getStore();
  if (call) call.browser = browser;
}

/** Wraps a registered tool's handler. The SDK has no public way to, so a change there fails at the start, not in use. */
function wrap (server, name, around) {
  const tool = server._registeredTools?.[name];
  if (typeof tool?.handler !== 'function') throw new Error(`Camoucat's server has no ${name} tool to follow.`);
  const handler = tool.handler.bind(tool);
  tool.handler = (args, extra) => around(() => handler(args, extra), args);
}

/** The tab each session of `server` is on: a Map of session id to {page, pages}. */
export function followTabs (server) {
  const sessions = new Map();
  wrap(server, 'session_open', async (open) => {
    const call = {};
    const result = await opening.run(call, open);
    if (result.isError || !call.browser) return result;
    const { session_id: id } = JSON.parse(result.content[0].text);
    const [page] = call.browser.contexts()[0].pages();
    const session = { page, pages: [] };
    const watch = (tab) => {
      session.pages.push(tab);
      tab.on('close', () => {
        session.pages = session.pages.filter((p) => p !== tab);
        if (session.page === tab && session.pages.length) session.page = session.pages.at(-1);
      });
    };
    watch(page);
    page.context().on('page', watch);
    call.browser.once('disconnected', () => sessions.delete(id));
    sessions.set(id, session);
    return result;
  });
  wrap(server, 'switch_tab', async (change, { session_id: id, index }) => {
    const target = sessions.get(id)?.pages[index];
    const result = await change();
    if (target && !result.isError) sessions.get(id).page = target;
    return result;
  });
  return sessions;
}

const answer = (value, isError = false) => ({ content: [{ type: 'text', text: JSON.stringify(value, null, 2) }], isError });

/**
 * Adds solve_captcha to `server`. `solver({apiKey, timeoutMs})` answers something with solve(page); `keyFile` holds the
 * key, read at each call so that adding one needs no restart; `sessionId` is the argument's schema. */
export function addSolveCaptcha (server, { solver, keyFile, timeoutMs, sessionId }) {
  const sessions = followTabs(server);
  const solving = new Set();
  server.registerTool('solve_captcha', {
    title: 'Solve a captcha',
    description: 'CaptchaKraken: solve the captcha on the page the session is on (checkbox, image grid, click, drag, ' +
      'slider or typed text). Call it when a captcha is what stops you, then snapshot again: the page may have changed. It can fail; ' +
      'after two failures on one page stop and tell the person.',
    inputSchema: { session_id: sessionId },
    annotations: { title: 'Solve a captcha', openWorldHint: true },
  }, async ({ session_id: id }) => {
    const session = sessions.get(id);
    if (!session) return answer({ error: `No open session ${id}. session_open starts one.` }, true);
    const apiKey = readFileSync(keyFile, 'utf8').trim();
    if (!apiKey) return answer({ error: 'Captcha solving is not set up: the module\'s captcha-key file is empty.' }, true);
    if (solving.has(id)) return answer({ error: 'A captcha is already being solved in this session.' }, true);
    solving.add(id);
    const { page } = session;
    const from = Date.now();
    try {
      const { isSolved } = await solver({ apiKey, timeoutMs }).solve(page);
      return answer({ solved: isSolved, seconds: Math.round((Date.now() - from) / 1000), url: page.url() }, !isSolved);
    } catch (e) {
      return answer({ solved: false, error: String(e.message).replaceAll(apiKey, '<key>').slice(0, 600) }, true);
    } finally {
      solving.delete(id);
    }
  });
}
