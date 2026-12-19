// SPDX-License-Identifier: AGPL-3.0-only

import { isIP } from 'node:net';

// Shared by chat and Inbox cards and personal agent results. The server
// validates references without fetching untrusted content on the owner's LAN.
export function mediaURL (value) {
  if (typeof value !== 'string' || value.length > 2000 || !/^https:\/\//.test(value) || /[\s\\]/.test(value)) return false;
  try {
    const url = new URL(value);
    const host = url.hostname.replace(/\.$/, '');
    return !url.username && !url.password && !url.port && !isIP(host) && !host.startsWith('[')
      && host.includes('.') && !/\.(localhost|local|internal|home\.arpa)$/.test(host);
  } catch { return false; }
}

export function mediaError (media) {
  if (!Array.isArray(media) || media.length > 20) return 'Expected at most 20 photos or videos';
  for (const m of media) {
    if (!m || !['image', 'video'].includes(m.type) || !mediaURL(m.url)) return 'Use an image or video with an HTTPS address';
    if (Object.hasOwn(m, 'preview') && !mediaURL(m.preview)) return 'Use an HTTPS address for the preview';
    if (Object.hasOwn(m, 'caption') && (typeof m.caption !== 'string' || m.caption.length > 300)) return 'Captions may have up to 300 characters';
    if (Object.keys(m).some(k => !Object.hasOwn({ type: 1, url: 1, preview: 1, caption: 1 }, k))) return 'Unexpected media field';
  }
  return null;
}
