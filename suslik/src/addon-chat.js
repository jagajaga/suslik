// SPDX-License-Identifier: AGPL-3.0-only

// "Add your add-on" on the apps' Add-ons screen (POST /api/v1/addons/chat): a new chat where Suslik asks what the
// owner wants, and the bot builds it with the add-on maker it already has: the addons skill (a function that runs on
// its own: openclaw/skills/addons) or the connectors skill (a new connection to a web API: openclaw/skills/connectors).
//
// The chat opens with ADDON_GREETING as Suslik's message. ADDON_CONTEXT goes to the bot as a hidden preface of the
// owner's first message there (the chat's meeting_context, as for chats made from meetings or other chats), so the
// bot reads his answer as an add-on request; after that it is in the session's history.

/** Suslik's first message in the chat. The apps show it as it comes; nothing else holds this text. */
export const ADDON_GREETING = "Hey! Describe what you want, and I'll make it an add-on: maybe a new connection, maybe a new function.";

/** The chat's name until the owner renames it. */
export const ADDON_CHAT_TITLE = 'New add-on';

/** What the bot is told with his first message, never shown to him. */
export const ADDON_CONTEXT = [
  'The owner opened this chat with "Add your add-on" on the Add-ons screen of the Suslik app. You greeted him with:',
  `"${ADDON_GREETING}"`,
  'His message below describes the add-on he wants. Build it with your add-on skills, never as a script for him to run:',
  '- something that should happen by itself with his data (on a schedule, or when something arrives): the addons skill;',
  '- a new connection to a service with an https API that is not in Settings > Connections yet: the connectors skill.',
  'Ask only for what is missing, then propose it so he can approve it in the app.',
].join('\n');

const nowSec = () => Math.floor(Date.now() / 1000);

/**
 * Makes the chat for `userId` and returns the chat as the other chat routes do, with `chatId` (the same as `id`).
 * The chat is listed at once (it has a message) and pushed to the owner's devices.
 */
export async function startAddonChat (bridge, store, userId) {
  const created = await bridge.createChat(ADDON_CHAT_TITLE, userId);
  store.updateChat(created.id, { meeting_context: ADDON_CONTEXT });
  const seed = store.addMessage(created.id, { role: 'assistant', text: ADDON_GREETING });
  const chat = store.updateChat(created.id, { last_read_id: seed.id, updated_at: nowSec() });
  bridge.emitChat(chat);
  const view = bridge.chatView(store.chatById(chat.id));
  return { ...view, chatId: view.id };
}
