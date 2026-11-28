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
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { fileURLToPath } from 'node:url';

export const SCHEMA_PATH = fileURLToPath(new URL('../connectors/schema.json', import.meta.url));
const CUSTOM_PREFIX = 'my-';
const EVERY_MIN_MINUTES = 30;
const EVERY_MAX_MINUTES = 7 * 24 * 60;
const MIN_WORDS = 4;
// Top-level names that end a host name only on a private network (see the engine).
const PRIVATE_SUFFIXES = ['local', 'internal', 'localhost'];
const LIST_SEPARATORS = /[,;|.:!?]/;
const HOST = /^[a-z0-9.-]+$/;
const EVERY = /^([0-9]+)([mhd])$/;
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
  }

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
      if (has(props, key)) this.check(props[key], item, child(path, key), out);
      else if (extra === false) {
        out.push(`${child(path, key)} is not a field a connector definition has.`);
        scanWords(item, child(path, key), out);
      } else if (isObject(extra)) this.check(extra, item, child(path, key), out);
    }
  }

  oneOf (branches, value, path, out) {
    const results = branches.map((b) => {
      const errs = [];
      const saved = this.templates.length;
      this.check(b, value, path, errs);
      if (errs.length) this.templates.length = saved;
      return errs;
    });
    const passing = results.filter((r) => !r.length);
    if (passing.length === 1) return;
    if (passing.length) { out.push(`${where(path)} matches more than one shape it may take.`); return; }
    // Name the branch the value means by its constants (auth's `kind`), and report its problems.
    const consts = new Map();
    const meant = [];
    branches.forEach((b, i) => {
      const props = this.resolve(b).properties || {};
      const fixed = Object.entries(props).map(([k, p]) => [k, this.resolve(p)]).filter(([, p]) => has(p, 'const'))
        .map(([k, p]) => [k, p.const]);
      for (const [k, c] of fixed) consts.set(k, [...(consts.get(k) || []), c]);
      if (fixed.length && isObject(value) && fixed.every(([k, c]) => value[k] === c)) meant.push(results[i]);
    });
    if (meant.length === 1) out.push(...meant[0]);
    else if (consts.size) for (const [k, cs] of consts) out.push(`${child(path, k)} must be one of: ${cs.join(', ')}.`);
    else out.push(`${where(path)} does not match any shape it may take.`);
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

const marked = (props, annotation) => Object.entries(props).filter(([, p]) => p[annotation]).map(([k]) => k);

/** The memory namespace a connector owns: cx_ and its id, dashes as underscores (twin of namespace_for). */
export const namespaceFor = (cid) => `cx_${cid.replace(/-/g, '_')}`;
/** Why another memory.group is refused: the same words as the engine's group_reason. */
export const groupReason = (cid) => `memory.group must be ${namespaceFor(cid)}: a connector's memory namespace is cx_ and its own id.`;

function rules (d, custom, props, templates, out) {
  const kind = has(d, 'kind') ? d.kind : 'fetch';
  if (custom) {
    if (!d.id.startsWith(CUSTOM_PREFIX)) {
      out.push(`id must start with '${CUSTOM_PREFIX}': the owner's own connectors never share a name with the catalog's.`);
    }
    if (kind !== 'fetch') out.push(`kind '${kind}' is for the catalog; the owner's own connectors fetch.`);
    for (const key of marked(props, 'x-catalog')) if (has(d, key)) out.push(`${key} is for the catalog's connectors only.`);
  } else {
    if (d.id.startsWith(CUSTOM_PREFIX)) {
      out.push(`id must not start with '${CUSTOM_PREFIX}': that prefix is for the owner's own connectors.`);
    }
    for (const key of marked(props, 'x-custom')) if (d[key]) out.push(`${key} is for the owner's own connectors only.`);
  }

  const group = isObject(d.memory) ? d.memory.group : undefined;
  if (group !== undefined && group !== namespaceFor(d.id)) out.push(groupReason(d.id));

  if (kind !== 'fetch') {
    for (const key of marked(props, 'x-engine')) {
      if (has(d, key)) out.push(`${key} has no meaning for a connector of kind '${kind}', which runs elsewhere.`);
    }
    if (kind === 'keys' && !has(d, 'keys')) {
      out.push("keys is required for a connector of kind 'keys': the names of the secrets it needs.");
    }
    return;
  }
  if (has(d, 'keys')) out.push("keys belongs to connectors of kind 'keys' only.");
  for (const key of ['domains', 'auth']) if (!has(d, key)) out.push(`${key} is required for a connector that fetches.`);
  if (!has(d, 'fetch') && !has(d, 'adapter')) {
    out.push('fetch is required: a connector says what it fetches (or, in the catalog, names its adapter).');
  }
  if (d.transform && !has(d, 'fetch')) out.push('transform needs fetch: it turns what was fetched into episodes.');

  const domains = d.domains || [];
  domains.forEach((dom, i) => { if (isPrivate(dom)) out.push(`domains[${i}] names ${dom}, a private network name.`); });
  (d.auth || []).forEach((a, i) => {
    if (custom && a.kind === 'oauth2') {
      out.push(`auth[${i}] is oauth2: signing in through OAuth is for the catalog's connectors only; the owner's own connectors paste a token.`);
    }
    for (const key of ['authorize', 'token']) if (a.kind === 'oauth2') checkUrl(a[key], `auth[${i}].${key}`, domains, out);
    const fields = has(a, 'field') ? [a.field] : (a.fields || []);
    fields.forEach((f, j) => {
      if (!has(f, 'pattern')) return;
      const at = has(a, 'field') ? `auth[${i}].field.pattern` : `auth[${i}].fields[${j}].pattern`;
      try { new RegExp(f.pattern); } catch (e) { // eslint-disable-line no-new
        out.push(`${at} is not a regular expression (${e.message}).`);
        return;
      }
      if (f.pattern.length > PATTERN_MAX) {
        out.push(`${at} is longer than ${PATTERN_MAX} characters.`);
      } else if (slowPattern(f.pattern)) {
        out.push(`${at} could take very long to check: a part that repeats must not itself repeat or choose between options (it is ${JSON.stringify(f.pattern.slice(0, 80))}).`);
      }
    });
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
/** The definition in `text`, checked; throws InvalidDefinition with every reason it is refused. */
export function loadDefinition (text, { custom }) {
  let d;
  try { d = JSON.parse(text); } catch (e) {
    throw new InvalidDefinition([`The definition is not valid JSON (${e.message}).`]);
  }
  const walker = new Walker(schema());
  const out = [];
  walker.check(walker.root, d, '', out);
  for (const [path, t] of walker.templates) if (!t.startsWith('https://')) wordsInTemplate(t, path, out);
  if (!out.length) rules(d, custom, walker.root.properties, walker.templates, out);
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

/** sha256 hex of the definition's canonical JSON, a newline and the transform: the engine's digest. */
export function definitionDigest (text, transform) {
  return createHash('sha256').update(`${canonical(JSON.parse(text))}\n${transform || ''}`, 'utf8').digest('hex');
}
