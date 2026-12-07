// SPDX-License-Identifier: AGPL-3.0-only
import { anchor } from './links.js';

export const MAC_DOWNLOAD_URL = 'https://github.com/jagajaga/suslik-mac/releases/latest/download/Suslik.dmg';
export const MAC_NOTE = 'Open Suslik and choose Run Suslik on This Mac. Keep the Mac on so your assistant can answer.';

export function macModel() {
  return { downloadLabel: 'Download Suslik for Mac', downloadUrl: MAC_DOWNLOAD_URL, note: MAC_NOTE };
}

export function renderMac(model, deps) {
  const download = anchor(model.downloadLabel, model.downloadUrl);
  if (download) download.className = 'button';
  return deps.card('Run it on your Mac', [download, deps.message(model.note, 'note')]);
}
