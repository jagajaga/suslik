// SPDX-License-Identifier: AGPL-3.0-only
// Where the pre-release-only module plugs in. Release builds never fill it.
let registeredHooks = null;

export function registerPrerelease(hooks) {
  registeredHooks = hooks;
}

export function prereleaseHooks() {
  return registeredHooks;
}
