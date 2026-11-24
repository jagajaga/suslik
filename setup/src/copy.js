// SPDX-License-Identifier: AGPL-3.0-only
// Copy text to the clipboard. Resolves true when the browser accepted it.
export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (e) {
    return false;
  }
}
