// SPDX-License-Identifier: AGPL-3.0-only

// The data files of a widget (docs/API.md "Widgets"): JSON an add-on keeps in the owner's vault, put in the page by the
// server. Only files under Add-ons/ are ever read, never through a link, and what they hold is text of others: it goes in
// the page as data that no browser runs.
import fs from 'node:fs';
import path from 'node:path';
import { BridgeError } from './bridge.js';

const ROOT = 'Add-ons';
export const DATA_LIMITS = { files: 5, bytes: 500 * 1024 };

const bad = (msg) => new BridgeError(400, msg);

/** A path as the bot may name it: under Add-ons/, no "..", nothing hidden, a .json file. */
const allowed = (file) => typeof file === 'string' && file.length <= 500 && file.endsWith('.json') && !/[\\\0]/.test(file) &&
  file.startsWith(`${ROOT}/`) && file.split('/').every((part) => part && !part.startsWith('.'));

/** The call's `data`, checked: {name: path in the vault}, or null when it has none. */
export function dataFiles (data) {
  if (data == null) return null;
  if (typeof data !== 'object' || Array.isArray(data)) throw bad(`data must be an object: a name for each file, and its path in the vault, under ${ROOT}/`);
  const files = Object.entries(data);
  if (files.length > DATA_LIMITS.files) throw bad(`data names ${files.length} files; the limit is ${DATA_LIMITS.files}`);
  for (const [name, file] of files) {
    if (!/^[A-Za-z]\w{0,39}$/.test(name)) throw bad('A name in data is letters, digits and _, starting with a letter');
    if (!allowed(file)) throw bad(`data.${name} must be a JSON file an add-on wrote, as its path in the vault, which starts with ${ROOT}/ and ends in .json`);
  }
  return files.length ? Object.fromEntries(files) : null;
}

/** Changes when one of the files does; nothing is read for it. */
export function dataStamp (vault, files) {
  return Object.values(files).map((file) => {
    try {
      const s = fs.lstatSync(path.join(vault, file));
      return `${s.ino}:${s.size}:${s.mtimeMs}`;
    } catch { return '-'; }
  }).join(' ');
}

function read (vault, file, most) {
  let fd;
  try {
    const at = path.join(fs.realpathSync(vault), file);
    if (fs.realpathSync(at) !== at) throw bad(`${file} is reached through a link`);
    fd = fs.openSync(at, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
    // What was opened is what was checked, also when a folder became a link in between.
    if (fs.existsSync('/proc/self/fd') && fs.readlinkSync(`/proc/self/fd/${fd}`) !== at) throw bad(`${file} is reached through a link`);
    const s = fs.fstatSync(fd);
    if (!s.isFile()) throw bad(`${file} is not a file`);
    if (s.size > most) throw bad(`The data files are larger than ${DATA_LIMITS.bytes / 1024} KB together`);
    return fs.readFileSync(fd, 'utf8');
  } catch (e) {
    if (e instanceof BridgeError) throw e;
    throw bad(`${file} is not in the vault, or cannot be read`);
  } finally {
    if (fd !== undefined) fs.closeSync(fd);
  }
}

/** The files as the element the page reads them from. */
export function dataElement (vault, files) {
  let left = DATA_LIMITS.bytes;
  const data = {};
  for (const [name, file] of Object.entries(files)) {
    const text = read(vault, file, left);
    left -= Buffer.byteLength(text);
    try { data[name] = JSON.parse(text.replace(/^\uFEFF/, '')); } catch { throw bad(`${file} is not valid JSON`); }
  }
  // Still JSON: no `<`, so nothing in a file ends the element or starts another; no `//`, so an address in a story is not
  // taken for something the page loads (widgets.js EXTERNAL).
  const json = JSON.stringify(data).replace(/</g, '\\u003c').replace(/\/\//g, '\\/\\/');
  return `<script type="application/json" id="suslik-data">${json}</script>`;
}
