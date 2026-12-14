// SPDX-License-Identifier: AGPL-3.0-only
// The asker page's fixed wording (the circles design, §9.1): every line it shows ships here, in the hash-pinned page.
// Words from the server reach the page only as owner-signed records (the display name and the holding reply), which
// it verifies first. {owner} is the verified display name, or the fallback when there is none.
export const WORDS = {
  en: {
    title: "Ask",
    owner_fallback: "the owner",
    holding: "I'll check with {owner}.",
    intro: "Ask {owner} a question. {owner} sees it and decides what to answer.",
    ai_note: "An AI service reads questions to sort them for {owner}.",
    no_ai: "No AI reads this",
    tz_note: "Your time zone ({tz}) is sent with your question, so times are shown in yours.",
    record_note: "{owner} keeps a record of questions and answers, sealed except while a question is open.",
    placeholder: "Your question",
    send: "Send",
    sending: "Sending…",
    counter: "{n} of {max}",
    create_passkey: "Create a passkey",
    create_why: "A passkey keeps this page yours. It stays on this device, and nobody else can ask in your name.",
    sign_in: "Sign in with your passkey",
    sent: "I'll check with {owner}.",
    waiting: "Waiting for {owner}.",
    no_answer_by: "No answer by {date} means none.",
    answered: "Answered {date}, visible until {date2}.",
    from_owner: "From {owner}",
    from_auto: "Automatic answer from {owner}",
    auto_note: "{owner} has questions like this answered automatically.",
    closed: "No answer.",
    unchecked: "An answer arrived that this page could not check, so it is not shown.",
    confirm_wait: "Waiting for {owner} to confirm this device.",
    confirm_code: "Send this code to {owner}:",
    confirm_why: "{owner} types it in to confirm this device is yours. Until then, questions get no answers.",
    too_long: "That question is too long. Keep it under {max} characters.",
    rate: "Too many questions for now. Try again later.",
    busy: "This Suslik is busy. Try again later.",
    cancelled: "The passkey was cancelled. Try again when you are ready.",
    storage_lost: "Open your invite link again on this device.",
    link_dead: "This link no longer works; ask for a new one.",
    reset: "This Suslik was reset; confirm with {owner} before you go on.",
    reset_go: "Make a new passkey",
    new_device: "Open your invite link on this device to see answers.",
    down: "This Suslik can't be reached; try later.",
    no_passkeys: "This browser can't make passkeys, which this page needs.",
    open_browser: "Open this link in your phone's own browser (Chrome on Android, Safari on iPhone).",
    open_android: "Open in Chrome",
    notify: "Notify me of answers",
    notify_on: "This device will be told when there is an answer or a code.",
    notify_off: "Notices are not available here.",
    history: "Your questions",
    you_asked: "You asked",
    error: "Something went wrong. Try again.",
  },
  ru: {
    title: "Вопрос",
    owner_fallback: "владелец",
    holding: "Я уточню у {owner}.",
    intro: "Задайте вопрос: {owner} увидит его и решит, что ответить.",
    ai_note: "Вопросы читает ИИ-сервис, чтобы рассортировать их для {owner}.",
    no_ai: "Без ИИ",
    tz_note: "Вместе с вопросом отправляется ваш часовой пояс ({tz}), чтобы время было указано по-вашему.",
    record_note: "{owner} хранит вопросы и ответы в зашифрованном виде; открыто — только пока вопрос не закрыт.",
    placeholder: "Ваш вопрос",
    send: "Отправить",
    sending: "Отправляю…",
    counter: "{n} из {max}",
    create_passkey: "Создать ключ доступа",
    create_why: "Ключ доступа хранится на этом устройстве: никто другой не сможет спросить от вашего имени.",
    sign_in: "Войти с ключом доступа",
    sent: "Я уточню у {owner}.",
    waiting: "Ждём ответа от {owner}.",
    no_answer_by: "Если ответа не будет до {date}, его не будет.",
    answered: "Ответ получен {date}, виден до {date2}.",
    from_owner: "От {owner}",
    from_auto: "Автоматический ответ: {owner}",
    auto_note: "На такие вопросы {owner} отвечает автоматически.",
    closed: "Ответа нет.",
    unchecked: "Пришёл ответ, который эта страница не смогла проверить, поэтому он не показан.",
    confirm_wait: "Ждём, пока {owner} подтвердит это устройство.",
    confirm_code: "Отправьте этот код {owner}:",
    confirm_why: "{owner} введёт его, чтобы подтвердить, что это устройство ваше. До этого на вопросы ответов не будет.",
    too_long: "Вопрос слишком длинный. Не больше {max} символов.",
    rate: "Слишком много вопросов. Попробуйте позже.",
    busy: "Сейчас этот Суслик занят. Попробуйте позже.",
    cancelled: "Ключ доступа не создан. Попробуйте ещё раз, когда будете готовы.",
    storage_lost: "Откройте ссылку-приглашение на этом устройстве ещё раз.",
    link_dead: "Эта ссылка больше не работает; попросите новую.",
    reset: "Этот Суслик был сброшен; прежде чем продолжить, уточните у {owner}.",
    reset_go: "Создать новый ключ доступа",
    new_device: "Чтобы видеть ответы, откройте ссылку-приглашение на этом устройстве.",
    down: "Этот Суслик сейчас недоступен; попробуйте позже.",
    no_passkeys: "Этот браузер не умеет создавать ключи доступа, а без них страница не работает.",
    open_browser: "Откройте ссылку в обычном браузере телефона (Chrome на Android, Safari на iPhone).",
    open_android: "Открыть в Chrome",
    notify: "Уведомлять об ответах",
    notify_on: "Это устройство получит уведомление, когда придёт ответ или код.",
    notify_off: "Уведомления здесь недоступны.",
    history: "Ваши вопросы",
    you_asked: "Вы спросили",
    error: "Что-то пошло не так. Попробуйте ещё раз.",
  },
};

export function pickLang(langs) {
  for (const l of langs || []) {
    const base = String(l).toLowerCase().split("-")[0];
    if (WORDS[base]) return base;
  }
  return "en";
}

// A value that opens a sentence starts with a capital ("the owner" at the start of a sentence is "The owner").
export function fill(text, vars) {
  return text.replace(/\{(\w+)\}/g, (m, k, at, all) => {
    if (!(k in vars)) return m;
    const v = String(vars[k]);
    return at === 0 || /[.!?]\s+$/.test(all.slice(0, at)) ? v.charAt(0).toLocaleUpperCase() + v.slice(1) : v;
  });
}
