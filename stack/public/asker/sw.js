// SPDX-License-Identifier: AGPL-3.0-only
// The asker page's service worker: it only shows the content-free notice desk-gate sends (no payload), in the page's
// own words, and opens the page. It caches nothing and fetches nothing.
const TEXT = {
  en: ["Suslik", "There is news for you: an answer, or a code to send."],
  ru: ["Суслик", "Для вас что-то есть: ответ или код, который нужно отправить."],
};

self.addEventListener("push", (event) => {
  const lang = (self.navigator.language || "en").toLowerCase().split("-")[0];
  const [title, body] = TEXT[lang] || TEXT.en;
  event.waitUntil(self.registration.showNotification(title, { body, tag: "suslik-asker" }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(self.clients.openWindow("/"));
});
