// SPDX-License-Identifier: AGPL-3.0-only
// A node --test reporter for scripts/ci-quarantine.py: one JSON line per test that finished, with its file, its
// own name, whether it passed, failed or was skipped, and why it failed. The same events on node 22 and 24 (the
// junit reporter of node 22 names no file). Used as `--test-reporter=scripts/node-test-results.mjs`.
export default async function* results(source) {
  for await (const event of source) {
    if (event.type !== 'test:pass' && event.type !== 'test:fail') continue;
    const d = event.data;
    const error = d.details?.error;
    yield `${JSON.stringify({
      outcome: event.type === 'test:pass' ? 'pass' : 'fail',
      file: d.file ?? null,
      name: d.name,
      nesting: d.nesting,
      suite: d.details?.type === 'suite',
      skip: d.skip !== undefined && d.skip !== false,
      todo: d.todo !== undefined && d.todo !== false,
      failureType: error?.failureType ?? null,
      error: error ? String(error.cause?.stack ?? error.cause ?? error.message ?? error).slice(0, 4000) : null,
    })}\n`;
  }
}
