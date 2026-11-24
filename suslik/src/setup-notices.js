// SPDX-License-Identifier: AGPL-3.0-only

// What a first run leaves off, said once in the Inbox at start-up so nothing is half-working in silence.

export const GRAPH_SMALL_MACHINE = 'This server has too little memory for the graph: its embedder needs 4 GB of memory or more.';
export const GRAPH_NO_KEY = 'The graph needs an API key to read facts out of your notes (Anthropic or OpenAI); a subscription has none it can use. Add one on the server: ./install secret ANTHROPIC_API_KEY (or OPENAI_API_KEY).';

/** Inbox items for what is off: { title, body, kind: 'setup', priority, dedupe }. Empty when everything is on. */
export function setupNotices ({ graphState = 'on', meetingsOn = true } = {}) {
  const out = [];
  if (graphState !== 'on') {
    out.push({
      title: 'Your knowledge graph is off',
      body: graphState === 'off-small-machine' ? GRAPH_SMALL_MACHINE : GRAPH_NO_KEY,
      kind: 'setup',
      priority: 'normal',
      dedupe: 'setup-graph-off',
    });
  }
  if (!meetingsOn) {
    out.push({
      title: 'Meetings are off',
      body: 'Meetings need an ElevenLabs key to turn speech into text. Add it with ./install secret ELEVENLABS_API_KEY, then run ./install module add meetings.',
      kind: 'setup',
      priority: 'normal',
      dedupe: 'setup-meetings-off',
    });
  }
  return out;
}

/**
 * Sends each notice once, ever: an owner row with the notice's dedupe key, dismissed or old, means it was already said.
 * (The inbox's own dedupe only covers live items from the last day.) A failure to send one is logged and does not stop the rest.
 */
export async function sendSetupNotices ({ inbox, notify, setup, userId = 1, log = () => {} }) {
  for (const { dedupe, ...n } of setupNotices(setup)) {
    try {
      const said = inbox.db.prepare('SELECT 1 FROM inbox WHERE user_id = ? AND dedupe_key = ? LIMIT 1').get(userId, dedupe);
      if (said) continue;
      await notify(userId, { ...n, dedupeKey: dedupe });
    } catch (e) { log(`setup notice ${dedupe} failed: ${e.message}`); }
  }
}
