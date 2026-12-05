// SPDX-License-Identifier: AGPL-3.0-only

// Waiting in tests for a condition, not for a number of milliseconds. A fixed sleep is a guess at how long the
// work takes; on a loaded CI box (six test files at once, other jobs, CPU quota stalls) the guess is wrong and a
// test fails that tests nothing broken. These wait for what the test needs and give up only after a deadline far
// past anything the work could take, so a real regression still fails, with a message saying what never came.

/** Resolves once `cond()` is truthy (its value), checking every few ms; throws after `timeout` ms naming `what`. */
export async function until (cond, { timeout = 10_000, every = 5, what = 'the condition' } = {}) {
  const deadline = Date.now() + timeout;
  for (;;) {
    const v = await cond();
    if (v) return v;
    if (Date.now() > deadline) throw new Error(`timed out after ${timeout} ms waiting for ${what}`);
    await new Promise((r) => setTimeout(r, every));
  }
}

/**
 * A round trip over a live `ws` socket: a ping, and its pong back. The server writes frames to a socket in order,
 * so whatever it sent before it saw the ping has arrived (and its 'message' handlers ran) when this resolves.
 * "The event was pushed as part of handling the request" is then a fact about order, not about milliseconds.
 */
export function roundTrip (ws) {
  return new Promise((resolve, reject) => {
    ws.once('pong', () => resolve());
    ws.ping((e) => { if (e) reject(e); });
  });
}

/** `promise`'s value, or a throw naming `what` if it has not settled in `timeout` ms (the timer is cleared either way). */
export async function settles (promise, { timeout = 10_000, what = 'it' } = {}) {
  let timer;
  const late = new Promise((resolve, reject) => { timer = setTimeout(() => reject(new Error(`${what} did not settle in ${timeout} ms`)), timeout); });
  try { return await Promise.race([promise, late]); } finally { clearTimeout(timer); }
}
