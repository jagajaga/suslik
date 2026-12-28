// SPDX-License-Identifier: AGPL-3.0-only
// addon-notes: before every turn, what the owner's add-ons keep in the vault goes into the assistant's context, so it
// answers from their notes without having to remember that they exist. See HOOK.md.
import { readFile } from "node:fs/promises";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

export const FILE_NAME = "ADDON_NOTES.md";
const FILE = join(dirname(fileURLToPath(import.meta.url)), "../../addon-notes.md");

/** A session other people read: its key names a group or a channel. */
export function isShared(sessionKey) {
  const parts = String(sessionKey ?? "").split(":");
  return parts.includes("group") || parts.includes("channel");
}

export function makeHandler({ file = FILE } = {}) {
  return async function handler(event) {
    if (event?.type !== "agent" || event.action !== "bootstrap") return;
    const ctx = event.context;
    if (!Array.isArray(ctx?.bootstrapFiles) || isShared(ctx.sessionKey ?? event.sessionKey)) return;
    const content = (await readFile(file, "utf8").catch(() => "")).trim(); // no file: no add-on is on
    if (!content) return;
    // First, so the bootstrap budget can never cut it.
    ctx.bootstrapFiles = [{ name: FILE_NAME, path: join(ctx.workspaceDir ?? ".", FILE_NAME), content, missing: false },
      ...ctx.bootstrapFiles.filter((f) => f?.name !== FILE_NAME)];
  };
}

export default makeHandler();
