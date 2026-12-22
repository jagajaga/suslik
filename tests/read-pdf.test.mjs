// SPDX-License-Identifier: AGPL-3.0-only
// Run inside the pinned gateway image with the checkout mounted read-only:
// node --test /check/tests/read-pdf.test.mjs
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const reader = fileURLToPath(new URL('../openclaw/bin/read-pdf.mjs', import.meta.url));

// A page of selectable text followed by a page containing only drawn shapes.
function mixedPdf () {
  const stream = s => `<< /Length ${s.length} >>\nstream\n${s}\nendstream`;
  const objects = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 /MediaBox [0 0 612 792] >>',
    '<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 5 0 R >> >> /Contents 6 0 R >>',
    '<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 7 0 R >>',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    stream('BT /F1 10 Tf 32 700 Td (Reference 9512. This page contains real selectable text and enough words to avoid a scan fallback.) Tj ET'),
    stream('20 20 80 80 re f')
  ];
  let pdf = '%PDF-1.4\n';
  let xref = 'xref\n0 8\n0000000000 65535 f \n';
  objects.forEach((obj, i) => {
    xref += String(pdf.length).padStart(10, '0') + ' 00000 n \n';
    pdf += `${i + 1} 0 obj\n${obj}\nendobj\n`;
  });
  return pdf + xref + 'trailer\n<< /Size 8 /Root 1 0 R >>\nstartxref\n' + pdf.length + '\n%%EOF\n';
}

function setup (t) {
  const dir = mkdtempSync(join(tmpdir(), 'pdf-test-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  mkdirSync(join(dir, 'media'));
  writeFileSync(join(dir, 'media', 'two pages.pdf'), mixedPdf());
  const run = (...args) => execFileSync(process.execPath, [reader, ...args], {
    env: { ...process.env, OPENCLAW_STATE_DIR: dir, OPENCLAW_WORKSPACE_DIR: dir }, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe']
  });
  return { dir, run };
}

test('rejects remote inputs and media paths outside the media directory before loading a parser', t => {
  const { run } = setup(t);
  assert.throws(() => run('media://..'), /Invalid media path/);
  assert.throws(() => run('https://example.org/file.pdf'), /Only local PDFs/);
});

test('reads text and puts scanned pages where view_image can open them', {
  skip: existsSync('/app/dist/index.js') ? false : 'requires the OpenClaw gateway image'
}, t => {
  const { dir, run } = setup(t);
  const result = run('media://two pages.pdf');
  assert.match(result, /Reference 9512/);
  const png = result.match(/Page 2 image for view_image: (.+)/)[1];
  assert.equal(dirname(dirname(png)), join(dir, '.openclaw', 'tmp'));
  assert.match(png, /\/suslik-pdf-[\w-]+\/page-2\.png$/);
  t.after(() => rmSync(dirname(png), { recursive: true, force: true }));
  assert.equal(readFileSync(png).subarray(1, 4).toString(), 'PNG');
  const first = run(join(dir, 'media', 'two pages.pdf'), '1');
  assert.match(first, /Next page: 2/);
  assert.doesNotMatch(first, /view_image/);
  assert.throws(() => run('media://two pages.pdf', '3'), /Invalid page range/);
});
