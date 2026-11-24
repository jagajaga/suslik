// SPDX-License-Identifier: AGPL-3.0-only
// Fake page service worker: on activation it fetches a third host (the harness must record it).
self.addEventListener('activate', (e) => {
  e.waitUntil(fetch('https://sw-fetch.example.org/ping', {mode: 'no-cors'}).catch(() => {}));
});
