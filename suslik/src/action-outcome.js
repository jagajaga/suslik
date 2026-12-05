// SPDX-License-Identifier: AGPL-3.0-only

// One shape for what an action the apps start is doing (docs/API.md "Action outcomes"), passed on from the connector
// service (scripts/action_outcome.py) with only its documented fields:
//   {state: queued|running|done|failed, since: epoch|null, at: epoch|null,
//    result: {count: int|null, unit}|null, reason: text|null}
// "done" always carries a result: count 0 is known to be nothing new, count null means the run finished without
// saying how much (show "Done", never "nothing new"). "failed" always carries a reason. Anything else is not passed on.

const STATES = new Set(['queued', 'running', 'done', 'failed']);
// a known count (0 or more), or null: the run did not say (unknown is not zero). A missing count is not passed on.
const countOk = (c) => c === null || (Number.isInteger(c) && c >= 0);
const epoch = (v) => (Number.isFinite(v) && v >= 0 ? Math.floor(v) : null);

/** The outcome as documented, or null when `o` is not a well-formed one (a done without a result is never sent). */
export function shapeOutcome (o) {
  if (!o || typeof o !== 'object' || !STATES.has(o.state)) return null;
  const r = o.result;
  const result = r && typeof r === 'object' && countOk(r.count) && typeof r.unit === 'string' && r.unit
    ? { count: r.count, unit: r.unit.slice(0, 40) } : null;
  const reason = typeof o.reason === 'string' && o.reason.trim() ? o.reason.slice(0, 300) : null;
  const out = { state: o.state, since: epoch(o.since), at: epoch(o.at), result, reason };
  return outcomeProblem(out) ? null : out;
}

/** '' when `o` keeps the rule (done has a result, failed a reason, queued/running a since); else what is wrong. */
export function outcomeProblem (o) {
  if (!o || typeof o !== 'object' || !STATES.has(o.state)) return 'not an outcome';
  if (o.state === 'done' && !(o.result && countOk(o.result.count) && o.result.unit)) return 'done without a result';
  if (o.state === 'failed' && !(typeof o.reason === 'string' && o.reason.trim())) return 'failed without a reason';
  if ((o.state === 'queued' || o.state === 'running') && o.since == null) return `${o.state} without since`;
  return '';
}

/** The outcome fields of an answer (state, since, at, result, reason) spread beside its older fields, or none. */
export function outcomeFields (o) {
  const s = shapeOutcome(o);
  return s || {};
}
