// SPDX-License-Identifier: AGPL-3.0-only
// In the gateway, skills are mounted outside /app. Use the gateway's bundled
// PDFium runtime directly, without installing anything or fetching URLs.
import { mkdir, mkdtemp, open, realpath, writeFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join, sep } from 'node:path';

async function localPath (file) {
  if (file.startsWith('media://')) {
    const media = await realpath(join(process.env.OPENCLAW_STATE_DIR || join(homedir(), '.openclaw'), 'media'));
    const path = await realpath(join(media, file.slice('media://'.length)));
    if (!path.startsWith(media + sep)) throw new Error('Invalid media path.');
    return path;
  }
  if (/^[a-z][a-z0-9+.-]*:/i.test(file)) throw new Error('Download the requested file first. Only local PDFs are supported.');
  return file;
}

async function read (args) {
  const render = args.includes('--render');
  const [file, range = '1-12', skip = '0', ...extra] = args.filter(a => a !== '--render');
  const match = /^(\d+)(?:-(\d+))?$/.exec(range);
  if (!file || extra.length || !match || !/^\d+$/.test(skip)) throw new Error('Usage: read-pdf.mjs FILE [PAGE or FIRST-LAST] [OFFSET] [--render]');
  const start = Number(match[1]);
  const end = Number(match[2] ?? match[1]);
  const handle = await open(await localPath(file), 'r');
  let bytes;
  try {
    const stat = await handle.stat();
    if (!stat.isFile() || !stat.size || stat.size > 100 * 1024 * 1024) throw new Error('Expected a non-empty local PDF up to 100 MiB.');
    bytes = await handle.readFile();
  } finally { await handle.close(); }
  const { openPdf, PdfPasswordError } = await import('/app/node_modules/clawpdf/dist/index.js');
  const pdf = await openPdf(bytes).catch(error => {
    if (error instanceof PdfPasswordError) throw new Error('This PDF requires an unlocked copy.');
    throw error;
  });
  try {
    await readPages(pdf, start, end, skip, render);
  } finally { pdf.destroy(); }
}

async function readPages (pdf, start, end, skip, render) {
  if (start < 1 || start > pdf.pageCount || end < start) throw new Error(`Invalid page range. This PDF has ${pdf.pageCount} pages.`);
  console.log(`PDF, ${pdf.pageCount} pages`);
  let folder, images = 0, budget = 24000;
  for (let n = start; n <= Math.min(end, pdf.pageCount); n++) {
    if (n >= start + 12 || budget <= 0) return console.log(`Continue at page ${n}.`);
    const page = pdf.page(n);
    try {
      const text = page.text().replaceAll('\0', '').trim();
      const offset = n === start ? Number(skip) : 0;
      if (offset > text.length) throw new Error('Offset exceeds page length.');
      if (render || text.length < 80) {
        if (images >= 3) return console.log(`Continue at page ${n}.`);
        if (!folder) {
          // view_image can be restricted to the agent workspace even when the
          // gateway shell has access to the system temporary directory.
          const scratch = join(process.env.OPENCLAW_WORKSPACE_DIR || process.cwd(), '.openclaw', 'tmp');
          await mkdir(scratch, { recursive: true, mode: 0o700 });
          folder = await mkdtemp(join(scratch, 'suslik-pdf-'));
        }
        const path = join(folder, `page-${n}.png`);
        const size = page.width >= page.height ? { width: 1800 } : { height: 1800 };
        await writeFile(path, await page.png({ ...size, forms: true }), { mode: 0o600 });
        images++;
        console.log(`Page ${n} image for view_image: ${path}`);
      }
      const chunk = text.slice(offset, offset + budget);
      if (chunk) console.log(`\n[Page ${n}]\n${chunk}`);
      budget -= chunk.length;
      if (offset + chunk.length < text.length) return console.log(`Continue with page ${n}, offset ${offset + chunk.length}.`);
    } finally { page[Symbol.dispose](); }
  }
  if (end < pdf.pageCount) console.log(`Next page: ${end + 1}.`);
}

try {
  await read(process.argv.slice(2));
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
