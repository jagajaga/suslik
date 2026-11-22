// SPDX-License-Identifier: AGPL-3.0-only

// Pinned chats in the owner's order: one truth on the server for every device
// (pins and favourites are synced between devices). A chat's place is chats.pin_rank (1 = top, 0 = not pinned); a newly
// pinned chat goes to the top, as in Telegram. Each change carries when it was made (`at`, ms, the device's clock,
// never later than the server's): per chat the newest change wins, so a change queued on a device that was offline
// never undoes one made since on another device. Unpinning is a change like any other and reaches every device.
// feature: chats.sync.pins_favourites

/** `at` as given by an app (ms), else now; never in the future, so a fast clock cannot freeze a chat's pin. */
export function changeTime (at, now = Date.now()) {
  const n = Number(at);
  return Number.isFinite(n) && n > 0 ? Math.min(Math.floor(n), now) : now;
}

/** The account's pinned chats, top first (deleted chats left out). */
export function pinnedRows (store, userId) {
  return store.db.prepare(`SELECT * FROM chats WHERE user_id = ? AND pinned = 1 AND deleted = 0
    ORDER BY pin_rank ASC, pin_at DESC, id DESC`).all(userId);
}

export function pinnedIds (store, userId) {
  return pinnedRows(store, userId).map((r) => r.id);
}

/** Writes [ids] as the account's pinned order 1..n; returns the ids whose rank changed. */
function writeOrder (store, rows, ids) {
  const before = new Map(rows.map((r) => [r.id, r.pin_rank]));
  const set = store.db.prepare('UPDATE chats SET pin_rank = ? WHERE id = ?');
  const moved = [];
  ids.forEach((id, i) => {
    if (before.get(id) !== i + 1) { set.run(i + 1, id); moved.push(id); }
  });
  return moved;
}

/**
 * Pins or unpins [chat] (a row of [userId]'s) as of [at]. Returns the ids of chats whose pin or place changed (empty
 * when nothing did: already so, or a newer change of this chat is in).
 */
export function setPin (store, chat, on, at) {
  if (at < chat.pin_at) return [];
  return store.tx(() => {
    const rows = pinnedRows(store, chat.user_id).filter((r) => r.id !== chat.id);
    const was = !!chat.pinned;
    store.db.prepare('UPDATE chats SET pin_at = ? WHERE id = ?').run(at, chat.id);
    if (was === on) return [];
    if (on) {
      store.db.prepare('UPDATE chats SET pinned = 1 WHERE id = ?').run(chat.id);
      const moved = writeOrder(store, rows, [chat.id, ...rows.map((r) => r.id)]);
      return [...new Set([chat.id, ...moved])];
    }
    store.db.prepare('UPDATE chats SET pinned = 0, pin_rank = 0 WHERE id = ?').run(chat.id);
    return [chat.id, ...writeOrder(store, rows, rows.map((r) => r.id))];
  });
}

/**
 * Reorders the account's pinned chats as of [at]: the pinned ones among [chatIds] take the top places in that order,
 * the others keep theirs after them. Never pins or unpins; a chat changed after [at] keeps its place. Returns the ids
 * whose place changed.
 */
export function reorderPins (store, userId, chatIds, at) {
  return store.tx(() => {
    const rows = pinnedRows(store, userId);
    const byId = new Map(rows.map((r) => [r.id, r]));
    const wanted = [...new Set((Array.isArray(chatIds) ? chatIds : []).map(Number))]
      .filter((id) => byId.has(id) && byId.get(id).pin_at <= at);
    if (!wanted.length) return [];
    const taken = new Set(wanted);
    const moved = writeOrder(store, rows, [...wanted, ...rows.filter((r) => !taken.has(r.id)).map((r) => r.id)]);
    const stamp = store.db.prepare('UPDATE chats SET pin_at = ? WHERE id = ?');
    for (const id of wanted) stamp.run(at, id);
    return moved;
  });
}
