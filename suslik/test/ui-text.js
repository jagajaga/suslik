// SPDX-License-Identifier: AGPL-3.0-only

// The UI text of the gateway, for ui-words.test.js: every string and template literal of a source file that has at
// least three words and a space, outside comments, regexes, imports, log calls (`logCalls`) and calls that take code
// or keys (`notText`), by the rules in tests/fixtures/ui-words.json (tests/ui_text.py reads the same file for the
// Python services). A template is read as one sentence: each `${…}` becomes `{}`, a date formatted into it
// (`dateExpr`) `{DATE}`, and an exception's own text (`rawError`) `{RAW}`.
import fs from 'node:fs';

export const RULES = JSON.parse(fs.readFileSync(new URL('../../tests/fixtures/ui-words.json', import.meta.url), 'utf8'));
const WORD = /\p{L}{2,}/gu;
const LOGS = new RegExp(RULES.logCalls);
const CODE = new RegExp(RULES.notText);
const RAW = new RegExp(RULES.rawError.js);
const DATE = new RegExp(RULES.dateExpr.js);
// after these a `/` starts a regex, not a division
const BEFORE_REGEX = /[(,=:[!&|?{};+\-*%<>~^]$|\b(?:return|typeof|case|do|else|in|of|new|delete|void|throw|yield|await)$/;

export const prose = (s) => s.includes(' ') && (s.match(WORD) || []).length >= 3;

/** [{line, text}] of every literal in `src` that is UI text. */
export function texts (src) {
  const out = [];
  const calls = [];            // the callee of each open parenthesis ('' when it is none)
  let i = 0;
  let line = 1;
  let last = '';               // the code just before the current position (for the regex and callee tests)
  const quiet = () => calls.some((c) => LOGS.test(c) || CODE.test(c));
  const lineOf = (at) => line + (src.slice(i, at).match(/\n/g) || []).length;

  function readString (q) {           // at the opening quote; returns its end
    let j = i + 1;
    let s = '';
    while (j < src.length && src[j] !== q) {
      if (src[j] === '\\') { s += unescape(src[j + 1]); j += 2; continue; }
      s += src[j++];
    }
    return [s, j + 1];
  }

  function readTemplate () {          // at the backtick; nested templates in ${} are read too
    let j = i + 1;
    let s = '';
    while (j < src.length && src[j] !== '`') {
      if (src[j] === '\\') { s += unescape(src[j + 1]); j += 2; continue; }
      if (src[j] === '$' && src[j + 1] === '{') {
        let depth = 1;
        let k = j + 2;
        while (k < src.length && depth) {
          if (src[k] === '{') depth++;
          else if (src[k] === '}') depth--;
          else if (src[k] === '`' || src[k] === '\'' || src[k] === '"') {   // a literal inside: skip it whole
            const q = src[k];
            k++;
            while (k < src.length && src[k] !== q) k += src[k] === '\\' ? 2 : 1;
          }
          k++;
        }
        const expr = src.slice(j + 2, k - 1).trim();
        s += RAW.test(expr) ? '{RAW}' : DATE.test(expr) ? '{DATE}' : '{}';
        j = k;
        continue;
      }
      s += src[j++];
    }
    return [s, j + 1];
  }

  while (i < src.length) {
    const c = src[i];
    const two = src.slice(i, i + 2);
    if (two === '//') { const e = src.indexOf('\n', i); i = e < 0 ? src.length : e; continue; }
    if (two === '/*') { const e = src.indexOf('*/', i + 2); line += (src.slice(i, e).match(/\n/g) || []).length; i = e + 2; continue; }
    if (c === '\n') { line++; i++; continue; }
    if (c === '\'' || c === '"' || c === '`') {
      const [s, end] = c === '`' ? readTemplate() : readString(c);
      const imported = /\b(?:from|import)\s*$/.test(last);
      if (!imported && !quiet() && prose(s)) out.push({ line, text: s });
      line = lineOf(end);
      i = end;
      last = '0';
      continue;
    }
    if (c === '/' && BEFORE_REGEX.test(last.trimEnd())) {          // a regex literal: skip it, classes included
      let j = i + 1;
      let inClass = false;
      while (j < src.length && (inClass || src[j] !== '/') && src[j] !== '\n') {
        if (src[j] === '\\') j++;
        else if (src[j] === '[') inClass = true;
        else if (src[j] === ']') inClass = false;
        j++;
      }
      i = j + 1;
      last = '0';
      continue;
    }
    if (c === '(') {
      const m = last.match(/([A-Za-z_$][\w$]*)\s*(?:\?\.)?\s*$/);
      calls.push(m ? m[1] : '');
    } else if (c === ')') {
      calls.pop();
    }
    last = (last + c).slice(-40);
    i++;
  }
  return out;
}

function unescape (ch) {
  return ch === 'n' ? '\n' : ch === 't' ? '\t' : ch ?? '';
}

export const allowed = (file, text, rule) => RULES.allow.some((a) => a.file === file && a.rule === rule && text.includes(a.text));

/** [{file, line, text, rule}] for each text that breaks a rule of `group` ('terms' or 'time') and is not allowed. */
export function findings (file, list, group) {
  const out = [];
  for (const t of list) {
    for (const r of RULES[group]) {
      if (new RegExp(r.pattern, r.anyCase ? 'i' : '').test(t.text) && !allowed(file, t.text, r.id)) out.push({ file, ...t, rule: r.id });
    }
  }
  return out;
}

export function brokenLines (file, list) {
  const nl = new RegExp(RULES.newline.pattern);
  return list.filter((t) => nl.test(t.text) && !allowed(file, t.text, 'newline')).map((t) => ({ file, ...t, rule: 'newline' }));
}
