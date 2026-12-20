// SPDX-License-Identifier: AGPL-3.0-only

// The personal agents contract, agents/v1 (contracts/agents/v1/agents.schema.json): an agent is data, never code.
// This reads the schema the apps vendor, checks a value against any of its definitions with a small JSON Schema
// reader (the keywords the schema uses, nothing more: no dependency), and adds the checks a schema cannot say
// (checkBundle): every key a layout or item names is one of the agent's fields, every status is in its pipeline,
// every action is one its permissions allow.
import fs from 'node:fs';
import { mediaError, mediaURL } from './interactive-media.js';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const CONTRACT = 'agents/v1';
export const CONTRACT_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', 'contracts', 'agents', 'v1');
export const SCHEMA_FILE = path.join(CONTRACT_DIR, 'agents.schema.json');

let cached = null;
/** The schema, read once. */
export function agentsSchema () {
  if (!cached) cached = JSON.parse(fs.readFileSync(SCHEMA_FILE, 'utf8'));
  return cached;
}

/** The layout types the apps draw natively, read from the schema's per-type rules (any other draws as a plain list). */
export function knownLayouts () {
  return agentsSchema().$defs.Layout.allOf.map((r) => r.if.properties.type.const);
}

function typeOf (v) {
  if (v === null) return 'null';
  if (Array.isArray(v)) return 'array';
  if (Number.isInteger(v)) return 'integer';
  return typeof v;
}

function typeOk (v, t) {
  const actual = typeOf(v);
  return t === actual || (t === 'number' && actual === 'integer');
}

function same (a, b) {
  return JSON.stringify(a) === JSON.stringify(b);
}

function resolve (root, ref) {
  if (!ref.startsWith('#/')) throw new Error(`unsupported $ref ${ref}`);
  return ref.slice(2).split('/').reduce((node, part) => node?.[part], root);
}

/** [errors] of `value` against `schema` (a node of `root`); each error is "<path>: <what>". */
export function validate (value, schema, root = schema, at = '$') {
  const errors = [];
  const err = (msg) => errors.push(`${at}: ${msg}`);
  if (schema === true || schema === undefined) return errors;
  if (schema === false) return [`${at}: not allowed`];
  if (schema.$ref) errors.push(...validate(value, resolve(root, schema.$ref), root, at));
  if (schema.type !== undefined) {
    const types = Array.isArray(schema.type) ? schema.type : [schema.type];
    if (!types.some((t) => typeOk(value, t))) {
      err(`expected ${types.join(' or ')}, got ${typeOf(value)}`);
      return errors;
    }
  }
  if ('const' in schema && !same(value, schema.const)) err(`must be ${JSON.stringify(schema.const)}`);
  if (schema.enum && !schema.enum.some((e) => same(e, value))) err(`must be one of ${schema.enum.map((e) => JSON.stringify(e)).join(', ')}`);
  if (typeof value === 'string') {
    if (schema.minLength !== undefined && [...value].length < schema.minLength) err(`shorter than ${schema.minLength}`);
    if (schema.maxLength !== undefined && [...value].length > schema.maxLength) err(`longer than ${schema.maxLength}`);
    if (schema.pattern && !new RegExp(schema.pattern, 'u').test(value)) err(`does not match ${schema.pattern}`);
  }
  if (typeof value === 'number') {
    if (schema.minimum !== undefined && value < schema.minimum) err(`below ${schema.minimum}`);
    if (schema.maximum !== undefined && value > schema.maximum) err(`above ${schema.maximum}`);
  }
  if (Array.isArray(value)) {
    if (schema.minItems !== undefined && value.length < schema.minItems) err(`fewer than ${schema.minItems} items`);
    if (schema.maxItems !== undefined && value.length > schema.maxItems) err(`more than ${schema.maxItems} items`);
    if (schema.uniqueItems && new Set(value.map((v) => JSON.stringify(v))).size !== value.length) err('items are not unique');
    if (schema.items) value.forEach((v, i) => errors.push(...validate(v, schema.items, root, `${at}[${i}]`)));
  }
  if (typeOf(value) === 'object') {
    for (const k of schema.required || []) if (!(k in value)) err(`missing ${k}`);
    const props = schema.properties || {};
    for (const [k, v] of Object.entries(value)) {
      const where = `${at}.${k}`;
      if (schema.propertyNames) errors.push(...validate(k, schema.propertyNames, root, `${where} (name)`));
      if (k in props) errors.push(...validate(v, props[k], root, where));
      else if (schema.additionalProperties === false) errors.push(`${where}: unknown field`);
      else if (typeof schema.additionalProperties === 'object') errors.push(...validate(v, schema.additionalProperties, root, where));
    }
  }
  for (const s of schema.allOf || []) errors.push(...validate(value, s, root, at));
  if (schema.anyOf && !schema.anyOf.some((s) => validate(value, s, root, at).length === 0)) err('matches none of anyOf');
  if (schema.oneOf) {
    const results = schema.oneOf.map((s) => validate(value, s, root, at));
    const ok = results.filter((r) => r.length === 0).length;
    if (ok !== 1) {
      // A typed value: say what is wrong with the branch its `type` names, not "matches none".
      const i = schema.oneOf.findIndex((s) => s.properties?.type?.const !== undefined && s.properties.type.const === value?.type);
      if (ok === 0 && i >= 0) errors.push(...results[i]);
      else err(ok === 0 ? 'matches none of oneOf' : 'matches more than one of oneOf');
    }
  }
  if (schema.if) {
    const branch = validate(value, schema.if, root, at).length === 0 ? schema.then : schema.else;
    if (branch) errors.push(...validate(value, branch, root, at));
  }
  return errors;
}

/** [errors] of `value` against one definition of the contract (`Agent`, `ResultItem`, …; default the Bundle). */
export function validateAs (value, def = 'Bundle') {
  const root = agentsSchema();
  const schema = def === 'Bundle' ? { $ref: '#/$defs/Bundle' } : { $ref: `#/$defs/${def}` };
  if (!root.$defs[def]) throw new Error(`no definition ${def}`);
  return validate(value, schema, root, def);
}

/** The value's field types a FieldDef type accepts. */
function valueTypeOk (defType, value) {
  return value && value.type === defType;
}

/** [errors] the schema cannot see: references between the agent's parts. */
export function checkAgent (agent) {
  const errors = [];
  const fields = new Map((agent.fields || []).map((f) => [f.key, f]));
  const statuses = new Set((agent.pipeline || []).map((p) => p.id));
  const perms = new Set(agent.permissions || []);
  if (fields.size !== (agent.fields || []).length) errors.push('agent.fields: a key appears twice');
  if (statuses.size !== (agent.pipeline || []).length) errors.push('agent.pipeline: a status appears twice');
  const layoutIds = new Set();
  for (const l of agent.layouts || []) {
    if (layoutIds.has(l.id)) errors.push(`layout ${l.id}: id appears twice`);
    layoutIds.add(l.id);
    const keys = [l.titleField, l.subtitleField, l.imageField, l.primaryField, l.bodyField, l.geoField, l.sort?.field,
      ...(l.metaFields || []), ...(l.columns || []), ...(l.series || []).map((s) => s.field)].filter(Boolean);
    for (const k of keys) if (!fields.has(k)) errors.push(`layout ${l.id}: ${k} is not one of the agent's fields`);
    for (const s of l.series || []) {
      const t = fields.get(s.field)?.type;
      if (t && t !== 'number' && t !== 'money') errors.push(`layout ${l.id}: series ${s.field} is ${t}, not number or money`);
    }
    for (const [role, type] of [['imageField', 'image'], ['geoField', 'geo']]) {
      const t = l[role] && fields.get(l[role])?.type;
      if (t && t !== type) errors.push(`layout ${l.id}: ${role} ${l[role]} is ${t}, not ${type}`);
    }
    for (const s of [l.doneStatus, ...(l.statuses || [])].filter(Boolean)) {
      if (!statuses.has(s)) errors.push(`layout ${l.id}: status ${s} is not in the pipeline`);
    }
  }
  errors.push(...checkActions(agent, agent.actions || [], 'agent.actions'));
  if (agent.state === 'paused' || agent.state === 'finished') {
    if (!agent.pauseReason) errors.push(`agent: ${agent.state} needs a pauseReason`);
  } else if (agent.pauseReason) errors.push(`agent: ${agent.state} has a pauseReason`);
  if (!perms.size) errors.push('agent.permissions: empty');
  return errors;
}

function checkActions (agent, actions, where, inherited = []) {
  const errors = [];
  const perms = new Set(agent.permissions || []);
  const fields = new Map((agent.fields || []).map((f) => [f.key, f]));
  const statuses = new Set((agent.pipeline || []).map((p) => p.id));
  const ids = new Set(inherited.map(a => a.id));
  for (const a of actions) {
    if (ids.has(a.id)) errors.push(`${where} ${a.id}: action id appears twice`);
    ids.add(a.id);
    if (!perms.has(a.kind)) errors.push(`${where} ${a.id}: ${a.kind} is not in the agent's permissions`);
    const p = a.payload || {};
    if (p.open && fields.get(p.open)?.type !== 'link') errors.push(`${where} ${a.id}: open ${p.open} is not a link field`);
    if (p.setStatus && !statuses.has(p.setStatus)) errors.push(`${where} ${a.id}: status ${p.setStatus} is not in the pipeline`);
    if (a.kind === 'act' && !p.intent) errors.push(`${where} ${a.id}: an act action says what to prepare (payload.intent)`);
    if (a.kind !== 'act' && p.intent) errors.push(`${where} ${a.id}: only act actions have an intent`);
    if ((p.feedback || p.rule || p.ask) && a.kind !== 'teach') errors.push(`${where} ${a.id}: feedback, rule and ask are teach payloads`);
  }
  return errors;
}

/** [errors] of an item against its agent. */
export function checkItem (agent, item) {
  const errors = [];
  const fields = new Map((agent.fields || []).map((f) => [f.key, f]));
  const statuses = new Set((agent.pipeline || []).map((p) => p.id));
  const where = `item ${item.id}`;
  if (item.media !== undefined) {
    const error = mediaError(item.media);
    if (error) errors.push(`${where}: ${error}`);
  }
  if (item.agentId !== agent.id) errors.push(`${where}: agentId ${item.agentId} is not ${agent.id}`);
  for (const [k, v] of Object.entries(item.fields || {})) {
    if (v?.type === 'image' && Array.isArray(v.urls) && v.urls.some(url => !mediaURL(url))) {
      errors.push(`${where}: field ${k} needs public HTTPS image addresses`);
    }
    const def = fields.get(k);
    if (!def) errors.push(`${where}: field ${k} is not one of the agent's fields`);
    else if (!valueTypeOk(def.type, v)) errors.push(`${where}: field ${k} is ${v?.type}, the agent says ${def.type}`);
  }
  for (const k of Object.keys(item.points || {})) {
    const t = fields.get(k)?.type;
    if (t !== 'number' && t !== 'money') errors.push(`${where}: points for ${k}, which is not a number or money field`);
  }
  if (statuses.size && !statuses.has(item.status)) errors.push(`${where}: status ${item.status} is not in the pipeline`);
  if (item.layout != null && !(agent.layouts || []).some((l) => l.id === item.layout)) errors.push(`${where}: layout ${item.layout} is not one of the agent's`);
  errors.push(...checkActions(agent, item.actions || [], `${where} action`, agent.actions || []));
  return errors;
}

/** [errors] of a whole bundle: the schema, then the references. */
export function checkBundle (bundle) {
  const errors = validateAs(bundle, 'Bundle');
  if (errors.length) return errors;
  const { agent } = bundle;
  errors.push(...checkAgent(agent));
  const itemIds = new Set();
  for (const item of bundle.items || []) {
    if (itemIds.has(item.id)) errors.push(`item ${item.id}: id appears twice`);
    itemIds.add(item.id);
    errors.push(...checkItem(agent, item));
  }
  const keys = new Set();
  for (const item of bundle.items || []) {
    if (keys.has(item.key)) errors.push(`item ${item.id}: key ${item.key} appears twice (one key is one item)`);
    keys.add(item.key);
  }
  const ruleIds = new Set((bundle.rules || []).map((r) => r.id));
  for (const r of bundle.rules || []) if (r.agentId !== agent.id) errors.push(`rule ${r.id}: agentId ${r.agentId} is not ${agent.id}`);
  for (const run of bundle.runs || []) {
    if (run.agentId !== agent.id) errors.push(`run ${run.id}: agentId ${run.agentId} is not ${agent.id}`);
    for (const s of run.steps || []) {
      if (s.runId && s.runId !== run.id) errors.push(`run ${run.id}: a step of run ${s.runId}`);
      if (s.ruleId && !ruleIds.has(s.ruleId)) errors.push(`run ${run.id}: step names rule ${s.ruleId}, which the bundle does not have`);
      if (s.itemId && !itemIds.has(s.itemId)) errors.push(`run ${run.id}: step names item ${s.itemId}, which the bundle does not have`);
    }
  }
  return errors;
}

/** GET /api/v1/agents/schema: the contract the apps vendor, so an app can tell which version the server speaks. */
export function registerAgentsContract (api) {
  api.get('/api/v1/agents/schema', async () => agentsSchema());
}
