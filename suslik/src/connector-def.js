// SPDX-License-Identifier: AGPL-3.0-only

// Connector definitions, checked by the gateway exactly as the engine checks them
// (connectors/engine/definition.py, whose docstrings say why each rule exists). The app shows a
// proposed definition's reasons before the owner approves it, so a definition the gateway accepts
// must be one the engine runs: the same schema file, the same rules, the same reasons, the same
// digest bytes. tests/fixtures/connectors holds the shared cases; both suites run them.
//
// The schema is connectors/schema.json at the repository root. The gateway's image is built from
// suslik/ alone, so suslik/connectors/schema.json is a copy of it (COPY connectors ./connectors in
// the Dockerfile), and test/connector-def.test.js fails when the copy drifts from the source.
import { readFileSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { createHash } from 'node:crypto';
import { fileURLToPath } from 'node:url';

export const SCHEMA_PATH = fileURLToPath(new URL('../connectors/schema.json', import.meta.url));
/** What an add-on may read (twin of definition.py ADDON_INPUTS): each comes with samples/<input>.json. */
export const ADDON_INPUTS = Object.freeze(Object.keys(JSON.parse(readFileSync(SCHEMA_PATH, 'utf8')).$defs.addon.properties.inputs.items.properties));
const escapeRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
/** samples/<input>.json for every input an add-on may read, and nothing else. */
export const ADDON_SAMPLE_RE = new RegExp(`^(${ADDON_INPUTS.map(escapeRe).join('|')})\\.json$`);
const CUSTOM_PREFIX = 'my-';
const EVERY_MIN_MINUTES = 30;
const EVERY_MAX_MINUTES = 7 * 24 * 60;
const RUN_EVERY_MIN_MINUTES = 1; // a catalog run's schedule.every; the owner's own: EVERY_MIN_MINUTES
// An add-on that reads only mail may run every 30 seconds (twin of definition.py ADDON_FAST_MIN_SECONDS).
const ADDON_FAST_MIN_SECONDS = 30;
const FAST_INPUTS = ['gmail'];
const MIN_WORDS = 4;
// Top-level names that end a host name only on a private network (see the engine).
const PRIVATE_SUFFIXES = ['local', 'internal', 'localhost'];
const LIST_SEPARATORS = /[,;|.:!?]/;
const HOST = /^[a-z0-9.-]+$/;
const EVERY = /^([0-9]+)([mhd])$/;
const DURATION = /^([0-9]+)([smhd])$/;
const UNIT_MINUTES = { m: 1, h: 60, d: 24 * 60 };
const PLACEHOLDER = /\{([a-zA-Z0-9_.]+)(\|[a-z0-9]+)?\}/g;
// Python's [^\W\d_] (letters of any script, and numerals that are not digits) and its \s.
const WORDLIKE = /^[\p{L}\p{Nl}\p{No}]+(?:[-'’ ][\p{L}\p{Nl}\p{No}]+)*$/u;
const CAMEL = /[a-z][A-Z]/;

let schemaCache = null;
const PATTERN_MAX = 200;
const BRACES = /^\{(\d+)(,(\d*))?\}/;

// [length, repeats] of the quantifier at p[i], or null (twin of definition.py _quantifier).
function quantifier(p, i) {
  if (p[i] === '*' || p[i] === '+') return [1, true];
  if (p[i] === '?') return [1, false];
  const m = BRACES.exec(p.slice(i));
  if (!m) return null;
  const unbounded = m[2] !== undefined && m[3] === '';
  const top = m[3] ? Number(m[3]) : Number(m[1]);
  return [m[0].length, unbounded || top > 1];
}

// A pattern that can take exponential time: a group that repeats and itself repeats or chooses (twin of slow_pattern).
function slowPattern(p) {
  const stack = [];
  let cur = [false, false];
  let last = null;
  let i = 0;
  while (i < p.length) {
    const c = p[i];
    if (c === '\\') {
      i += 2; last = null;
    } else if (c === '[') {
      i += 1;
      while (i < p.length && p[i] !== ']') i += p[i] === '\\' ? 2 : 1;
      i += 1; last = null;
    } else if (c === '(') {
      stack.push(cur);
      cur = [false, false]; last = null;
      i += 1;
      if (p.startsWith('?', i)) {
        i += 2;
        if (p[i - 1] === '<' && p[i] !== '=' && p[i] !== '!') {
          const j = p.indexOf('>', i);
          i = j < 0 ? p.length : j + 1;
        }
      }
    } else if (c === ')') {
      const closed = cur;
      cur = stack.length ? stack.pop() : [false, false];
      cur[0] = cur[0] || closed[0];
      i += 1; last = closed;
    } else if (c === '|') {
      cur[1] = true; i += 1; last = null;
    } else {
      const q = '*+?{'.includes(c) ? quantifier(p, i) : null;
      if (q === null) { i += 1; last = null; continue; }
      const [size, repeats] = q;
      if (repeats) {
        if (last !== null && (last[0] || last[1])) return true;
        cur[0] = true;
      }
      i += size;
      if (p[i] === '?' || p[i] === '+') i += 1;
      last = null;
    }
  }
  return false;
}

function schema () {
  if (!schemaCache) schemaCache = JSON.parse(readFileSync(SCHEMA_PATH, 'utf8'));
  return schemaCache;
}

/** The facets an extension can have (§3) and the places a description is read at, in the schema's order. */
export const FACETS = Object.freeze([...schema().$defs.facet.enum]);
export const PLACES = Object.freeze([...schema().$defs.place.enum]);

/** The facets `d` has, in the schema's order (twin of definition.facets): a top-level field of the facet's
 * name, or the kind the schema's x-facets says stands for one. */
export function facetsOf (d) {
  const aliases = schema().properties.kind['x-facets'];
  const have = new Set(Object.keys(d).filter((k) => FACETS.includes(k)));
  if (typeof d.kind === 'string' && Object.hasOwn(aliases, d.kind)) have.add(aliases[d.kind]);
  return FACETS.filter((f) => have.has(f));
}

/** A refused definition: `reasons` are plain sentences, one per problem. */
export class InvalidDefinition extends Error {
  constructor (reasons) {
    super(reasons.join('; '));
    this.reasons = reasons;
  }
}

const where = (path) => path || 'the definition';
const child = (path, key) => (path ? `${path}.${key}` : key);
const chars = (s) => Array.from(s);
const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
const has = (o, k) => Object.hasOwn(o, k);

/** The word-like test of scripts/check_vocabularies.py (connectors/engine/wordlike.py). */
export function wordlike (s, caps = false) {
  s = s.trim();
  return Boolean(s) && WORDLIKE.test(s) && !CAMEL.test(s) && s.split(/\s+/).length <= 3 &&
    (caps || !(chars(s).length > 1 && s.toUpperCase() === s));
}

function readNumber (v) {
  if (typeof v === 'number') return Number.isFinite(v) ? v : null;
  if (typeof v === 'string' && v.trim() !== '') { const x = Number(v); return Number.isFinite(x) ? x : null; }
  return null;
}

// Halves away from zero, after cleaning the scaled value of binary noise (template.py's _half_up).
function halfUp (x, places = 0) {
  const scale = 10 ** places;
  return Math.sign(x) * Math.floor(Number((Math.abs(x) * scale).toFixed(9)) + 0.5) / scale;
}

// The filters templates have, as the engine's template.Filters renders them: `{x|name}` calls the
// static method `name`, and a definition naming a filter this class lacks is refused.
export class TemplateFilters {
  static round (v) { const x = readNumber(v); return x === null ? null : String(halfUp(x)); }
  static round1 (v) { const x = readNumber(v); return x === null ? null : halfUp(x, 1).toFixed(1); }
  static minutes (v) {
    const x = readNumber(v);
    if (x === null) return null;
    const total = halfUp(x / 60);
    const h = Math.floor(total / 60); const m = total % 60;
    return h ? `${h} h ${m} min` : `${m} min`;
  }

  static date (v) {
    if (typeof v === 'string' && /^[0-9]{4}-[0-9]{2}-[0-9]{2}/.test(v)) return v.slice(0, 10);
    const x = readNumber(v);
    return x === null ? null : new Date(x * 1000).toISOString().slice(0, 10);
  }

  static percent (v) { const x = readNumber(v); return x === null ? null : `${halfUp(x * 100)}%`; }
}

export function hasFilter (name) {
  return Object.hasOwn(TemplateFilters, name) && typeof TemplateFilters[name] === 'function';
}

function filterNames (tpl) {
  return [...tpl.matchAll(PLACEHOLDER)].filter((m) => m[2]).map((m) => m[2].slice(1));
}

// ── the schema walker ─────────────────────────────────────────────────────────────────────────
// One check per JSON Schema type, dispatched by the type's name: null when the value has it,
// else how to say what was expected.
class Types {
  static string (v) { return typeof v === 'string' ? null : 'text'; }
  static integer (v) { return Number.isInteger(v) ? null : 'a whole number'; }
  static number (v) { return typeof v === 'number' ? null : 'a number'; }
  static boolean (v) { return typeof v === 'boolean' ? null : 'true or false'; }
  static object (v) { return isObject(v) ? null : 'an object'; }
  static array (v) { return Array.isArray(v) ? null : 'a list'; }
}

function wordsInList (items, path, out) {
  const words = items.filter((s) => typeof s === 'string' && wordlike(s));
  if (words.length >= MIN_WORDS) {
    out.push(`${where(path)} is a list of words (${words.slice(0, 6).join(', ')}); a connector says what it ` +
      'fetches, it does not classify by lists of words (docs/NO_VOCABULARIES.md).');
  }
}

function wordsInTemplate (text, path, out) {
  const words = text.split(LIST_SEPARATORS).filter((p) => wordlike(p)).map((p) => p.trim());
  if (words.length >= MIN_WORDS) {
    out.push(`${where(path)} spells out a list of words (${words.slice(0, 6).join(', ')}); templates say ` +
      'what was fetched, they do not hold lists of words (docs/NO_VOCABULARIES.md).');
  }
}

function scanWords (value, path, out) {
  if (Array.isArray(value)) {
    wordsInList(value, path, out);
    value.forEach((item, i) => scanWords(item, `${path}[${i}]`, out));
  } else if (isObject(value)) {
    for (const [k, item] of Object.entries(value)) scanWords(item, child(path, k), out);
  }
}

class Walker {
  constructor (root) {
    this.root = root;
    this.templates = []; // [path, text] of every string marked x-template
    this.refs = []; // [path, name, x-refers] of every name that must resolve
    this.regexes = []; // [path, pattern] of every string marked x-regex
    this.catalog = []; // paths of nested fields and shapes marked x-catalog
    this.paths = []; // [path, value] of every string marked x-path
  }

  lists () { return [this.templates, this.refs, this.regexes, this.catalog, this.paths]; }
  found () { return this.lists().map((l) => l.length); }
  // Drop what a shape that did not match recorded.
  forget (saved) { this.lists().forEach((l, i) => { l.length = saved[i]; }); }

  resolve (node) {
    while (has(node, '$ref')) {
      let target = this.root;
      for (const part of node.$ref.replace(/^[#/]+/, '').split('/')) target = target[part];
      const rest = { ...node };
      delete rest.$ref;
      node = { ...target, ...rest };
    }
    return node;
  }

  check (node, value, path, out) {
    node = this.resolve(node);
    const w = where(path);
    if (has(node, 'const') && value !== node.const) { out.push(`${w} must be ${JSON.stringify(node.const)}.`); return; }
    if (has(node, 'enum') && !node.enum.includes(value)) { out.push(`${w} must be one of: ${node.enum.join(', ')}.`); return; }
    if (has(node, 'type')) {
      const expected = Types[node.type](value);
      if (expected) { out.push(`${w} must be ${expected}.`); return; }
    }
    if (typeof value === 'string') this.string(node, value, path, out);
    else if (typeof value === 'number') {
      if (has(node, 'minimum') && value < node.minimum) out.push(`${w} must be at least ${node.minimum}.`);
      if (has(node, 'maximum') && value > node.maximum) out.push(`${w} must be at most ${node.maximum}.`);
    } else if (Array.isArray(value)) this.array(node, value, path, out);
    else if (isObject(value)) this.object(node, value, path, out);
    if (has(node, 'oneOf')) this.oneOf(node.oneOf, value, path, out);
  }

  string (node, value, path, out) {
    const w = where(path);
    const n = chars(value).length;
    if (has(node, 'minLength') && n < node.minLength) {
      out.push(node.minLength === 1 ? `${w} must not be empty.` : `${w} must be at least ${node.minLength} characters long.`);
    }
    if (has(node, 'maxLength') && n > node.maxLength) out.push(`${w} must be at most ${node.maxLength} characters long.`);
    if (has(node, 'pattern') && !new RegExp(node.pattern, 'u').test(value)) {
      const shown = JSON.stringify(chars(value).slice(0, 80).join(''));
      out.push(has(node, 'x-form') ? `${w} must be ${node['x-form']} (it is ${shown}).`
        : `${w} is not in the form it must have (it is ${shown}).`);
    }
    if (node['x-template']) this.templates.push([path, value]);
    if (has(node, 'x-refers')) this.refs.push([path, value, node['x-refers']]);
    if (node['x-regex']) this.regexes.push([path, value]);
    if (node['x-path']) this.paths.push([path, value]);
  }

  array (node, value, path, out) {
    const w = where(path);
    if (has(node, 'minItems') && value.length < node.minItems) {
      out.push(`${w} must hold at least ${node.minItems} item${node.minItems !== 1 ? 's' : ''}.`);
    }
    if (has(node, 'maxItems') && value.length > node.maxItems) out.push(`${w} may hold at most ${node.maxItems} items.`);
    if (!node['x-identifiers']) wordsInList(value, path, out);
    if (has(node, 'items')) value.forEach((item, i) => this.check(node.items, item, `${path}[${i}]`, out));
  }

  object (node, value, path, out) {
    const w = where(path);
    if (has(node, 'maxProperties') && Object.keys(value).length > node.maxProperties) {
      out.push(`${w} may hold at most ${node.maxProperties} entries.`);
    }
    for (const key of node.required || []) if (!has(value, key)) out.push(`${child(path, key)} is required.`);
    const props = node.properties || {};
    const extra = has(node, 'additionalProperties') ? node.additionalProperties : true;
    for (const [key, item] of Object.entries(value)) {
      if (has(node, 'propertyNames')) this.check(node.propertyNames, key, `${child(path, key)} (its name)`, out);
      if (has(props, key)) {
        if (path && this.resolve(props[key])['x-catalog']) this.catalog.push(child(path, key));
        this.check(props[key], item, child(path, key), out);
      } else if (extra === false) {
        out.push(`${child(path, key)} is not a field a connector definition has.`);
        scanWords(item, child(path, key), out);
      } else if (isObject(extra)) this.check(extra, item, child(path, key), out);
    }
  }

  oneOf (branches, value, path, out) {
    const results = branches.map((b) => {
      const errs = [];
      const saved = this.found();
      this.check(b, value, path, errs);
      if (errs.length) this.forget(saved);
      return errs;
    });
    const passing = results.filter((r) => !r.length);
    if (passing.length === 1) {
      if (this.resolve(branches[results.indexOf(passing[0])])['x-catalog']) this.catalog.push(path);
      return;
    }
    if (passing.length) { out.push(`${where(path)} matches more than one shape it may take.`); return; }
    // Name the branch the value means by its constants (auth's `kind`), and report its problems.
    const consts = new Map();
    const meant = [];
    branches.forEach((b, i) => {
      // Only the constants a branch requires pick it: an optional one (oauth2's client) does not.
      const node = this.resolve(b);
      const props = node.properties || {};
      const required = node.required || [];
      const fixed = Object.entries(props).filter(([k]) => required.includes(k)).map(([k, p]) => [k, this.resolve(p)])
        .filter(([, p]) => has(p, 'const'))
        .map(([k, p]) => [k, p.const]);
      for (const [k, c] of fixed) consts.set(k, [...(consts.get(k) || []), c]);
      if (fixed.length && isObject(value) && fixed.every(([k, c]) => value[k] === c)) meant.push(results[i]);
    });
    if (meant.length === 1) out.push(...meant[0]);
    else if (consts.size) for (const [k, cs] of consts) out.push(`${child(path, k)} must be one of: ${cs.join(', ')}.`);
    else {
      // Without constants, the value means the one shape of its type whose fields it uses.
      const fitting = results.filter((errs, i) => this.fits(this.resolve(branches[i]), value));
      if (fitting.length === 1) out.push(...fitting[0]);
      else out.push(`${where(path)} does not match any shape it may take.`);
    }
  }

  fits (node, value) {
    if (has(node, 'type') && Types[node.type](value)) return false;
    return !isObject(value) || Object.keys(value).every((k) => has(node.properties || {}, k));
  }
}

// ── hosts and URLs ────────────────────────────────────────────────────────────────────────────
/** `host` is one of `domains`: an exact name, or exactly one label under a `*.` wildcard. */
export function hostAllowed (host, domains) {
  host = host.toLowerCase().replace(/\.+$/, '');
  for (let d of domains) {
    d = d.toLowerCase();
    if (d.startsWith('*.')) {
      const dot = host.indexOf('.');
      if (dot > 0 && host.slice(dot + 1) === d.slice(2)) return true;
    } else if (host === d) return true;
  }
  return false;
}

const lastLabel = (host) => host.slice(host.lastIndexOf('.') + 1);
const isPrivate = (host) => PRIVATE_SUFFIXES.includes(lastLabel(host));
// Every top-level domain starts with a letter; a host whose last label does not is an address.
const ipLike = (host) => host.startsWith('[') || !/^[A-Za-z]/.test(lastLabel(host));

function urlHost (url, path, out) {
  const w = where(path);
  if (!url.startsWith('https://')) { out.push(`${w} must start with https:// (${chars(url).slice(0, 80).join('')}).`); return null; }
  const authority = url.slice('https://'.length).split(/[/?#]/)[0];
  if (authority.includes('@')) { out.push(`${w} must not carry a user name or password.`); return null; }
  let host = authority; let port = '';
  if (!host.startsWith('[') && host.includes(':')) {
    const i = host.lastIndexOf(':');
    port = host.slice(i + 1);
    host = host.slice(0, i);
  }
  host = host.toLowerCase();
  if (port && port !== '443') { out.push(`${w} uses port ${port}; connectors reach the internet on port 443 only.`); return null; }
  if (ipLike(host) || host.includes(':')) { out.push(`${w} names an IP address (${host}); a connector names its hosts.`); return null; }
  if (!host || !HOST.test(host) || !host.includes('.')) {
    out.push(`${w} has no host name written out (${chars(authority).slice(0, 80).join('')}).`);
    return null;
  }
  if (isPrivate(host)) { out.push(`${w} names ${host}, a private network name.`); return null; }
  return host;
}

function checkUrl (url, path, domains, out) {
  const host = urlHost(url, path, out);
  if (host !== null && !hostAllowed(host, domains)) {
    out.push(`${path}: ${host} is outside the connector's domains (${domains.join(', ') || 'none'}).`);
  }
}

// ── the rules a schema cannot say ─────────────────────────────────────────────────────────────
function everyMinutes (every) {
  const m = EVERY.exec(every);
  return m ? Number(m[1]) * UNIT_MINUTES[m[2]] : null;
}

/** An add-on's schedule.every in seconds (twin of definition.py addon_every_seconds). */
function addonEverySeconds (every) {
  const m = DURATION.exec(every);
  if (!m) return null;
  return Number(m[1]) * (m[2] === 's' ? 1 : 60 * UNIT_MINUTES[m[2]]);
}

const marked = (props, annotation) => Object.entries(props).filter(([, p]) => p[annotation]).map(([k]) => k);

/** The memory namespace a connector owns: cx_ and its id, dashes as underscores (twin of namespace_for). */
export const namespaceFor = (cid) => `cx_${cid.replace(/-/g, '_')}`;
/** Why another memory.group is refused: the same words as the engine's group_reason. */
export const groupReason = (cid) => `memory.group must be ${namespaceFor(cid)}: a connector's memory namespace is cx_ and its own id.`;

// a, b and c.
const joinNames = (names) => (names.length === 1 ? names[0] : `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`);

// A run's cron line: minute hour * * weekday, as the scheduler reads it (twin of _CRON_FIELDS): per field its name,
// its bounds, and the highest number it takes (a weekday's 7 is Sunday again).
const CRON_FIELDS = [['the minute', 0, 59, 59], ['the hour', 0, 23, 23], null, null, ['the weekday', 0, 6, 7]];
const CRON_PART = /^(\*|[0-9]+(?:-[0-9]+)?)(?:\/([0-9]+))?$/;

function cronFieldOk (spec, lo, hi, top) {
  return spec.split(',').every((part) => {
    const m = CRON_PART.exec(part);
    if (!m || (m[2] !== undefined && Number(m[2]) < 1)) return false;
    if (m[1] === '*') return true;
    const [x, y] = m[1].split('-');
    const a = Number(x);
    const b = y !== undefined ? Number(y) : (m[2] !== undefined ? hi : a);
    return lo <= a && a <= top && lo <= b && b <= top && a <= b;
  });
}

// Why a run's cron line cannot be scheduled, or null (twin of _cron_reason).
function cronReason (line, where) {
  const f = line.split(/\s+/).filter(Boolean);
  if (f.length !== 5) return null; // the schema's pattern says so
  if (f[2] !== '*' || f[3] !== '*') {
    return `${where} is "${line}"; its day of the month and its month must be *: a run fires by minute, hour and weekday.`;
  }
  for (let k = 0; k < 5; k++) {
    const rule = CRON_FIELDS[k];
    if (rule && !cronFieldOk(f[k], rule[1], rule[2], rule[3])) {
      return `${where} is "${line}"; ${rule[0]} must be *, a number, a range or a step, each within ${rule[1]}-${rule[2]}.`;
    }
  }
  return null;
}

function runMinutes (every) {
  const m = DURATION.exec(every);
  if (!m) return null;
  const n = Number(m[1]);
  return m[2] === 's' ? n / 60 : n * UNIT_MINUTES[m[2]];
}

// A relative path, or a location's part after data: or vault:, that steps out of where it is rooted (twin of _climbs).
function climbs (path) {
  const i = path.indexOf(':');
  return (i < 0 ? path : path.slice(i + 1)).split('/').some((part) => part === '.' || part === '..');
}

// A pattern matched against what a person types or a service prints (twin of _check_pattern).
function checkPattern (pattern, at, out) {
  try { new RegExp(pattern); } catch (e) { // eslint-disable-line no-new
    out.push(`${at} is not a regular expression (${e.message}).`);
    return;
  }
  if (pattern.length > PATTERN_MAX) {
    out.push(`${at} is longer than ${PATTERN_MAX} characters.`);
  } else if (slowPattern(pattern)) {
    out.push(`${at} could take very long to check: a part that repeats must not itself repeat or choose between options (it is ${JSON.stringify(pattern.slice(0, 80))}).`);
  }
}

const isFile = (p) => Boolean(statSync(p, { throwIfNoEntry: false })?.isFile());

// The one extension standard's rules: names resolve, paths stay inside, schedules and grants hold (twin of _extension_rules).
function extensionRules (d, custom, walker, baseDir, out) {
  for (const [path, name, ref] of walker.refs) {
    const have = new Set((d[ref.in] || []).filter(isObject).map((e) => e[ref.by]));
    if (!have.has(name)) out.push(`${path} names '${name}', which is not the ${ref.by} of any entry in ${ref.in}.`);
  }
  for (const ref of Object.values(walker.root.$defs).filter((v) => has(v, 'x-refers')).map((v) => v['x-refers'])) {
    const seen = new Set();
    (d[ref.in] || []).forEach((e, i) => {
      if (seen.has(e[ref.by])) {
        out.push(`${ref.in}[${i}].${ref.by} '${e[ref.by]}' is used twice; each entry in ${ref.in} has its own ${ref.by}.`);
      }
      seen.add(e[ref.by]);
    });
  }
  for (const [path, value] of walker.paths) {
    if (climbs(value)) out.push(`${path} climbs out of its directory (a part of it is . or ..).`);
  }
  for (const [path, value] of walker.regexes) checkPattern(value, path, out);

  const floor = custom ? EVERY_MIN_MINUTES : RUN_EVERY_MIN_MINUTES;
  const jobsOf = new Map();
  (d.runs || []).forEach((r, i) => {
    const schedule = r.schedule || {};
    const every = schedule.every;
    const minutes = every === undefined ? null : runMinutes(every);
    if (minutes !== null && minutes < floor) out.push(`runs[${i}].schedule.every is ${every}; it must be at least ${floor}m.`);
    if (has(schedule, 'cron') && has(schedule, 'every')) {
      out.push(`runs[${i}].schedule has both cron and every: a run keeps one clock, and on may go with either.`);
    }
    (schedule.cron || []).forEach((line, j) => {
      const why = typeof line === 'string' ? cronReason(line, `runs[${i}].schedule.cron[${j}]`) : null;
      if (why) out.push(why);
    });
    const job = r.job || `${d.id}-${r.id}`;
    if (d.runs.slice(0, i).some((x) => x.id === r.id)) return; // an id used twice is said above
    if (jobsOf.has(job)) out.push(`runs[${i}] has the job name ${job}, as runs[${jobsOf.get(job)}] has: each run has its own job.`);
    if (!jobsOf.has(job)) jobsOf.set(job, i);
  });

  (d.egress || []).forEach((e, i) => {
    if (has(e, 'tls') && isPrivate(e.tls)) out.push(`egress[${i}].tls names ${e.tls}, a private network name.`);
    if (has(e, 'tcp') && baseDir !== null && baseDir !== undefined && !isFile(join(baseDir, `${e.tcp}.json`))) {
      out.push(`egress[${i}].tcp names the range set '${e.tcp}', but there is no ${e.tcp}.json next to the description.`);
    }
  });

  if (has(d, 'backup')) {
    const b = d.backup;
    if (has(b, 'stores') && has(b, 'none')) {
      out.push('backup has both stores and none: it names what is kept, or says why nothing is.');
    } else if (!has(b, 'stores') && !has(b, 'none')) {
      out.push('backup needs stores, or none saying in one sentence why nothing is kept.');
    }
    (Array.isArray(b.check) ? b.check : []).forEach((c, i) => {
      if (isObject(c) && c.is === 'counts' && b.consistency !== 'snapshot') {
        out.push(`backup.check[${i}] is counts, which only a snapshot's copy is checked by: consistency must be snapshot.`);
      }
    });
    (Array.isArray(b.exclude) ? b.exclude : []).forEach((e, i) => {
      if (!isObject(e)) return;
      if (has(e, 'glob') === has(e, 'why')) {
        out.push(`backup.exclude[${i}] has a glob inside its store, or why the whole store is left out (one of the two).`);
      } else if (has(e, 'why') && Array.isArray(b.stores) && b.stores.includes(e.store)) {
        out.push(`backup.exclude[${i}] leaves out the whole store ${e.store}, which backup.stores names.`);
      }
    });
  }

  if (has(d, 'adapterModules') && !has(d, 'adapter')) out.push('adapterModules names what an adapter imports: it needs adapter.');

  if (has(d, 'tools')) {
    const t = d.tools;
    if (has(t, 'service') && has(t, 'upstream')) {
      out.push("tools has both service and upstream: the MCP server is the extension's own service or one https upstream.");
    } else if (!has(t, 'service') && !has(t, 'upstream')) {
      out.push('tools needs service or upstream: where the assistant reaches the MCP server.');
    }
    if (has(t, 'upstream')) urlHost(t.upstream, 'tools.upstream', out);
  }

  if (has(d, 'memory')) {
    const m = d.memory;
    if (has(m, 'source')) {
      if (has(m, 'group') || has(m, 'kind')) {
        out.push('memory has both source and group or kind: an engine connector gives group and kind, a catalog extension gives source.');
      }
    } else {
      for (const key of ['group', 'kind']) if (!has(m, key)) out.push(`memory.${key} is required.`);
    }
    // A service that already runs somewhere (legacy.module) keeps the memory its owner has: D25, G11.
    if (has(m, 'source') && isObject(d.legacy) && d.legacy.module) {
      if (!has(m, 'default')) out.push('memory.default is required with legacy.module: carry keeps the memory a running installation has.');
      else if (m.default !== 'carry') out.push('memory.default must be carry with legacy.module: a service that is already running keeps its memory.');
    }
  }

  (d.auth || []).forEach((a, i) => {
    if (a.kind === 'keys' && !has(d, 'keys')) {
      out.push("keys is required for an auth of kind 'keys': the names of the secrets it needs.");
    }
    if (a.kind === 'embedded-web') urlHost(a.url, `auth[${i}].url`, out);
  });
  if (isObject(d.price) && has(d.price, 'url')) urlHost(d.price.url, 'price.url', out);
}

// (path, location) of every store's `at` and every publish's `to` (twin of _locations).
function locations (d) {
  const of = (key, field, name) => (Array.isArray(d[key]) ? d[key] : [])
    .map((e, i) => [`${name}[${i}].${field}`, isObject(e) ? e[field] : undefined]).filter(([, at]) => at !== undefined);
  return [...of('stores', 'at', 'stores'), ...of('publish', 'to', 'publish')];
}

// A location (or a location's default) in the Suslik checkout: checkout, or checkout:<dir> (twin of _in_checkout).
function inCheckout (at) {
  const value = isObject(at) ? at.default : at;
  return typeof value === 'string' && value.split(':')[0] === 'checkout';
}

// Fields an add-on does not have beside its addon block (twin of definition.py ADDON_NOT_WITH).
const ADDON_NOT_WITH = ['fetch', 'episodes', 'facts', 'adapter', 'transform', 'upload', 'tools', 'memory', 'brief'];

// What the schema cannot say about an add-on (twin of definition.py _addon_rules, same reasons).
function addonRules (d, out) {
  const a = d.addon;
  for (const key of ADDON_NOT_WITH) {
    if (has(d, key)) out.push(`${key} has no place beside addon: an add-on reads through its inputs and writes through its outputs.`);
  }
  const s = a.schedule;
  const given = ['at', 'every', 'after'].filter((k) => has(s, k));
  if (given.length !== 1) out.push('addon.schedule says exactly one of at, every or after.');
  if (has(s, 'on') && !has(s, 'at')) out.push('addon.schedule.on needs at: the time of day it runs on those days.');
  if (has(s, 'on') && new Set(s.on).size !== s.on.length) out.push('addon.schedule.on names a day twice.');
  if (has(s, 'every')) {
    const seconds = addonEverySeconds(s.every);
    const read = (a.inputs || []).flatMap((e) => Object.keys(e));
    const fast = read.length > 0 && read.every((k) => FAST_INPUTS.includes(k));
    const floor = fast ? ADDON_FAST_MIN_SECONDS : EVERY_MIN_MINUTES * 60;
    if (seconds === null || seconds < floor || seconds > EVERY_MAX_MINUTES * 60) {
      out.push(`addon.schedule.every is ${s.every}; it must be between 30m and 7d (30s for an add-on that reads only mail).`);
    }
  }
  for (const name of ['inputs', 'outputs']) {
    (a[name] || []).forEach((e, i) => {
      if (Object.keys(e).length !== 1) out.push(`addon.${name}[${i}] names exactly one ${name === 'inputs' ? 'source' : 'place'}.`);
    });
  }
  const kinds = (a.outputs || []).flatMap((e) => Object.keys(e));
  if (kinds.length !== new Set(kinds).size) out.push('addon.outputs names the same kind of place twice.');
  const read = new Set((a.inputs || []).filter((e) => has(e, 'vault')).map((e) => e.vault.folder.toLowerCase()));
  for (const e of a.outputs || []) {
    if (has(e, 'vault') && read.has(e.vault.folder.toLowerCase())) out.push('addon writes into the vault folder it reads: choose another folder for what it writes.');
  }
  if (a.recipe) {
    if (!kinds.includes('backupCopy') || kinds.length !== 1) out.push('addon.recipe backup-copy writes one backupCopy and nothing else.');
    for (const key of ['inputs', 'params', 'packages']) {
      const v = a[key];
      if (v && (Array.isArray(v) ? v.length : Object.keys(v).length)) out.push(`addon.${key} has no place beside a recipe, which reads what it is made for.`);
    }
    if (!has(s, 'after')) out.push('addon.schedule for backup-copy is after: backup.');
  } else {
    if (has(a, 'with')) out.push('addon.with belongs to a recipe.');
    if (has(s, 'after')) out.push('addon.schedule.after is for a recipe; an add-on of its own runs at a time or every so often.');
    if (kinds.includes('backupCopy')) out.push('addon.outputs backupCopy is the backup-copy recipe\'s.');
  }
  const mailInputs = (a.inputs || []).filter((e) => has(e, 'gmail'));
  const mail = new Set(mailInputs.map((e) => e.gmail.account));
  if (mail.size !== mailInputs.length) out.push('addon.inputs reads the same gmail account twice: name each account once.');
  const names = (a.packages || []).map((p) => p.split('==')[0]);
  if (new Set(names).size !== names.length) out.push('addon.packages names a library twice.');
  const folders = (a.inputs || []).filter((e) => has(e, 'files')).map((e) => `${e.files.account}/${e.files.folder}`);
  if (new Set(folders).size !== folders.length) out.push('addon.inputs reads the same files folder twice: name each folder once.');
  if ((a.inputs || []).some((e) => has(e, 'files') && has(e.files, 'look') && !has(e.files, 'list'))) out.push('addon.inputs files.look needs list: it looks at photos and videos the add-on gets the names of.');
  for (const e of a.outputs || []) {
    if (has(e, 'mailForward') && !mail.has(e.mailForward.account)) out.push('addon.outputs mailForward forwards mail of an account its gmail input does not read: it may forward only the emails Suslik read for it.');
    if (has(e, 'mailForward') && new Set(e.mailForward.to.map((t) => t.toLowerCase())).size !== e.mailForward.to.length) out.push('addon.outputs mailForward names an address twice.');
  }
  if ((a.inputs || []).length && (d.domains || []).length) out.push('domains has no place beside addon.inputs: an add-on that reads your data does not reach the internet, so nothing it reads can leave.');
  (d.auth || []).forEach((au, i) => {
    if (au.kind !== 'none' && au.kind !== 'token') out.push(`auth[${i}] is ${au.kind}: an add-on takes no key, or one pasted token.`);
    if (au.kind === 'token' && !(d.domains && d.domains.length)) out.push(`auth[${i}] is a token, but the add-on names no host to send it to (domains).`);
  });
}

function rules (d, custom, place, walker, baseDir, out) {
  const props = walker.root.properties;
  const templates = walker.templates;
  const kind = has(d, 'kind') ? d.kind : 'fetch';
  if (custom) {
    if (!d.id.startsWith(CUSTOM_PREFIX)) {
      out.push(`id must start with '${CUSTOM_PREFIX}': the owner's own connectors never share a name with the catalog's.`);
    }
    if (kind !== 'fetch') out.push(`kind '${kind}' is for the catalog; the owner's own connectors fetch.`);
    for (const key of marked(props, 'x-catalog')) if (has(d, key)) out.push(`${key} is for the catalog's connectors only.`);
    for (const path of walker.catalog) out.push(`${path} is for the catalog's connectors only.`);
  } else {
    if (d.id.startsWith(CUSTOM_PREFIX)) {
      out.push(`id must not start with '${CUSTOM_PREFIX}': that prefix is for the owner's own connectors.`);
    }
    for (const key of marked(props, 'x-custom')) if (d[key]) out.push(`${key} is for the owner's own connectors only.`);
  }

  // Where a description is read, and the kinds that belong there.
  if (kind === 'platform' && place !== 'platform') out.push("kind 'platform' is for the platform's own descriptions (place platform).");
  if (place === 'platform' && kind !== 'platform') out.push("kind must be 'platform' for a description of the platform's own parts.");
  if (kind === 'destination' && place !== 'destination') {
    out.push("kind 'destination' is for the backup destinations' descriptions (place destination).");
  }
  if (place === 'destination' && kind !== 'destination') out.push("kind must be 'destination' for a description of a backup destination.");
  if (kind === 'platform') {
    const allowed = marked(props, 'x-platform');
    for (const key of Object.keys(d)) {
      if (!allowed.includes(key)) out.push(`${key} has no place in a platform description, which may have only ${joinNames(allowed)}.`);
    }
  }
  if (kind !== 'platform') {
    for (const [path, at] of locations(d)) {
      if (inCheckout(at)) out.push(`${path} is in the checkout, where only the platform's own parts keep anything.`);
    }
  }
  if (kind !== 'destination') {
    for (const key of marked(props, 'x-destination')) if (has(d, key)) out.push(`${key} is for destination descriptions only.`);
  }

  const group = isObject(d.memory) ? d.memory.group : undefined;
  if (group !== undefined && group !== namespaceFor(d.id)) out.push(groupReason(d.id));

  extensionRules(d, custom, walker, baseDir, out);
  if (has(d, 'addon')) addonRules(d, out);

  if (kind !== 'fetch') {
    // An engine field means something for another kind only where the schema's x-kinds says so; a platform
    // description's other fields were refused above, with the fields it may have.
    for (const key of marked(props, 'x-engine')) {
      if (!has(d, key) || (props[key]['x-kinds'] || []).includes(kind)) continue;
      if (kind === 'platform' && !props[key]['x-platform']) continue;
      out.push(`${key} has no meaning for a connector of kind '${kind}', which runs elsewhere.`);
    }
    if (kind === 'keys' && !has(d, 'keys')) {
      out.push("keys is required for a connector of kind 'keys': the names of the secrets it needs.");
    }
    if (kind === 'account') {
      if (!has(d, 'auth')) {
        out.push("auth is required for a description of kind 'account': it holds the sign-in the extensions using it share.");
      }
    }
    (d.auth || []).forEach((a, i) => {
      for (const key of ['authorize', 'token']) if (a.kind === 'oauth2') urlHost(a[key], `auth[${i}].${key}`, out);
    });
    return;
  }
  // An extension with a facet hosted outside the engine (runs, a service, tools, …) need not fetch; one that
  // fetches (or names an adapter) still says its domains and how it signs in.
  const hosted = marked(props, 'x-hosted').some((k) => has(d, k));
  if (!hosted) {
    if (has(d, 'keys') && !(d.auth || []).some((a) => a.kind === 'keys')) out.push("keys belongs to connectors of kind 'keys' only.");
    for (const key of ['domains', 'auth']) if (!has(d, key)) out.push(`${key} is required for a connector that fetches.`);
    if (!has(d, 'fetch') && !has(d, 'adapter')) {
      out.push('fetch is required: a connector says what it fetches (or, in the catalog, names its adapter).');
    }
  } else if (has(d, 'fetch') || has(d, 'adapter')) {
    for (const key of ['domains', 'auth']) if (!has(d, key)) out.push(`${key} is required for a connector that fetches.`);
  }
  if (d.transform && !has(d, 'fetch') && !has(d, 'upload')) out.push('transform needs fetch: it turns what was fetched into episodes.');

  const domains = d.domains || [];
  domains.forEach((dom, i) => { if (isPrivate(dom)) out.push(`domains[${i}] names ${dom}, a private network name.`); });
  (d.auth || []).forEach((a, i) => {
    if (custom && a.kind === 'oauth2') {
      out.push(`auth[${i}] is oauth2: signing in through OAuth is for the catalog's connectors only; the owner's own connectors paste a token.`);
    }
    for (const key of ['authorize', 'token']) {
      if (a.kind !== 'oauth2') continue;
      if (hosted && !has(d, 'domains')) urlHost(a[key], `auth[${i}].${key}`, out);
      else checkUrl(a[key], `auth[${i}].${key}`, domains, out);
    }
  });
  if (has(d, 'link')) urlHost(d.link.url, 'link.url', out);

  const ids = new Set();
  (d.fetch || []).forEach((f, i) => {
    if (ids.has(f.id)) out.push(`fetch[${i}].id '${f.id}' is used twice; each fetch has its own id.`);
    ids.add(f.id);
    checkUrl(f.url, `fetch[${i}].url`, domains, out);
    const minutes = everyMinutes(f.every);
    if (minutes === null || minutes < EVERY_MIN_MINUTES || minutes > EVERY_MAX_MINUTES) {
      out.push(`fetch[${i}].every is ${f.every}; it must be between 30m and 7d.`);
    }
    if (has(f, 'items') && has(f, 'zip')) {
      out.push(`fetch[${i}] has both items and zip; an answer's items are either a list or parallel arrays.`);
    }
  });
  if (has(d, 'fetch')) {
    const refs = [
      ...(d.episodes || []).map((e, i) => [`episodes[${i}].from`, e.from]),
      ...(d.facts || []).map((e, i) => [`facts[${i}].from`, e.from]),
      ...((d.brief || {}).from || []).map((r, i) => [`brief.from[${i}]`, r]),
    ];
    for (const [at, ref] of refs) if (!ids.has(ref)) out.push(`${at} names '${ref}', which no fetch has as its id.`);
  }

  for (const [path, text] of templates) {
    for (const name of filterNames(text)) {
      if (!hasFilter(name)) out.push(`${path} uses the filter '${name}', which templates do not have.`);
    }
  }
}

// ── entry points ──────────────────────────────────────────────────────────────────────────────
/** The definition in `text`, checked; throws InvalidDefinition with every reason it is refused (twin of
 * definition.load). `place` is where it is read ($defs.place); custom means place custom. `baseDir` is the
 * description's directory: when given, the range sets egress tcp grants name must exist there. */
export function loadDefinition (text, { custom = false, place = 'catalog', baseDir = null } = {}) {
  if (custom) place = 'custom';
  if (!PLACES.includes(place)) throw new TypeError(`place must be one of ${PLACES.join(', ')}, not ${JSON.stringify(place)}`);
  custom = place === 'custom';
  let d;
  try { d = JSON.parse(text); } catch (e) {
    throw new InvalidDefinition([`The definition is not valid JSON (${e.message}).`]);
  }
  const walker = new Walker(schema());
  const out = [];
  walker.check(walker.root, d, '', out);
  for (const [path, t] of walker.templates) if (!t.startsWith('https://')) wordsInTemplate(t, path, out);
  if (!out.length) rules(d, custom, place, walker, baseDir, out);
  if (out.length) throw new InvalidDefinition([...new Set(out)]);
  return d;
}

// Keys in code-point order, as Python's sort_keys orders them (JavaScript's default sort compares
// UTF-16 units, which differs above U+FFFF).
function byCodePoint (a, b) {
  const x = chars(a); const y = chars(b);
  for (let i = 0; i < Math.min(x.length, y.length); i++) {
    const d = x[i].codePointAt(0) - y[i].codePointAt(0);
    if (d) return d;
  }
  return x.length - y.length;
}

function canonical (v) {
  if (Array.isArray(v)) return `[${v.map(canonical).join(',')}]`;
  if (isObject(v)) {
    return `{${Object.keys(v).sort(byCodePoint).map((k) => `${JSON.stringify(k)}:${canonical(v[k])}`).join(',')}}`;
  }
  return JSON.stringify(v);
}

/** sha256 hex of the definition's canonical JSON, a newline and the transform (and an add-on's files, {name: text}, as one
 * more newline and their JSON with sorted keys): the engine's digest. */
function sortedJson (files) {
  return JSON.stringify(Object.fromEntries(Object.keys(files).sort(byCodePoint).map((k) => [k, files[k]])));
}

export function definitionDigest (text, transform, files = null) {
  let bytes = `${canonical(JSON.parse(text))}\n${transform || ''}`;
  if (files && Object.keys(files).length) bytes += `\n${sortedJson(files)}`;
  return createHash('sha256').update(bytes, 'utf8').digest('hex');
}
