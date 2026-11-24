// SPDX-License-Identifier: AGPL-3.0-only
// Keeps secrets out of logs: every registered value, and its URL-encoded and base64 forms, is
// replaced by ***<name>*** and, under GitHub Actions, masked in the runner's own log too.

const MIN_LENGTH = 6;

export class Secrets {
  #entries = []; // {form, name}, longest form first

  add(name, value) {
    if (typeof value !== 'string' || value.length < MIN_LENGTH) return;
    const forms = new Set([value, encodeURIComponent(value), Buffer.from(value, 'utf8').toString('base64')]);
    for (const form of forms) {
      if (form.length < MIN_LENGTH || this.#entries.some((e) => e.form === form)) continue;
      this.#entries.push({form, name});
      if (process.env.GITHUB_ACTIONS === 'true') process.stdout.write(`::add-mask::${form}\n`);
    }
    this.#entries.sort((a, b) => b.form.length - a.form.length);
  }

  redact(text) {
    let out = String(text);
    for (const {form, name} of this.#entries) out = out.split(form).join(`***${name}***`);
    return out;
  }
}

export const NO_SECRETS = new Secrets();
