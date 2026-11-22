// SPDX-License-Identifier: AGPL-3.0-only

// feature: files.sort_search
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { fileType, FILE_TYPES } from '../src/file-types.js';

test('file types: the rule both apps mirror, checked in order image, video, audio, pdf, archive, document, other', () => {
  const t = (name, mime = '', kind = '') => fileType({ name, mimeType: mime, kind });
  assert.deepEqual(FILE_TYPES, ['image', 'pdf', 'document', 'audio', 'video', 'archive', 'other']);
  assert.equal(t('IMG_1.HEIC'), 'image');
  assert.equal(t('scan', 'image/png'), 'image');
  assert.equal(t('photo.bin', '', 'photo'), 'image');
  assert.equal(t('clip.MOV'), 'video');
  assert.equal(t('x', 'video/mp4'), 'video');
  assert.equal(t('voice', '', 'voice'), 'audio');
  assert.equal(t('song.flac'), 'audio');
  assert.equal(t('rec.ogg', 'audio/ogg'), 'audio');
  assert.equal(t('Deck v3.PDF'), 'pdf');
  assert.equal(t('download', 'application/pdf'), 'pdf');
  assert.equal(t('backup.tar.gz'), 'archive');
  assert.equal(t('a', 'application/x-7z-compressed'), 'archive');
  assert.equal(t('a', 'application/zip'), 'archive');
  assert.equal(t('notes.md', 'text/markdown'), 'document');
  assert.equal(t('budget.xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'), 'document');
  assert.equal(t('Keynote.key'), 'document');
  assert.equal(t('data.json', 'application/json'), 'document');
  assert.equal(t('book.epub'), 'document');
  assert.equal(t('setup.dmg', 'application/octet-stream'), 'other');
  assert.equal(t('noext'), 'other');
  assert.equal(fileType({ name: 'a.pdf', mime: 'application/pdf' }), 'pdf', 'the files table spells it mime');
  assert.equal(fileType(), 'other');
});
