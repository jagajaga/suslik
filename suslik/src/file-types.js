// SPDX-License-Identifier: AGPL-3.0-only

// What kind of file a thing is, as the Files pages filter it.
// Both apps mirror this rule for gateways older than the `type` field; keep the three in step.
// feature: files.sort_search

export const FILE_TYPES = ['image', 'pdf', 'document', 'audio', 'video', 'archive', 'other'];

const EXT = {
  image: ['jpg', 'jpeg', 'png', 'gif', 'webp', 'heic', 'heif', 'bmp', 'tif', 'tiff', 'svg'],
  video: ['mp4', 'mov', 'm4v', 'webm', 'mkv', 'avi'],
  audio: ['mp3', 'm4a', 'ogg', 'oga', 'opus', 'wav', 'flac', 'aac'],
  pdf: ['pdf'],
  archive: ['zip', 'rar', '7z', 'tar', 'gz', 'tgz', 'bz2', 'xz', 'zst'],
  document: ['txt', 'md', 'markdown', 'csv', 'tsv', 'json', 'xml', 'html', 'htm', 'yaml', 'yml', 'log', 'doc', 'docx', 'xls', 'xlsx',
    'ppt', 'pptx', 'odt', 'ods', 'odp', 'rtf', 'pages', 'numbers', 'key', 'epub'],
};

/** image | pdf | document | audio | video | archive | other, from the name, MIME type and the attachment's kind. */
export function fileType ({ name = '', mime = '', mimeType = '', kind = '' } = {}) {
  const m = String(mime || mimeType || '').toLowerCase();
  const ext = (/\.([a-z0-9]+)$/i.exec(String(name || ''))?.[1] || '').toLowerCase();
  const k = String(kind || '');
  if (m.startsWith('image/') || k === 'photo' || EXT.image.includes(ext)) return 'image';
  if (m.startsWith('video/') || k === 'video' || EXT.video.includes(ext)) return 'video';
  if (m.startsWith('audio/') || k === 'audio' || k === 'voice' || EXT.audio.includes(ext)) return 'audio';
  if (m === 'application/pdf' || ext === 'pdf') return 'pdf';
  if (/^application\/(zip|x-zip-compressed|x-7z-compressed|x-rar|vnd\.rar|x-tar|gzip|x-gzip|x-bzip2|x-xz|zstd)/.test(m) || EXT.archive.includes(ext)) return 'archive';
  if (m.startsWith('text/') || /msword|officedocument|opendocument|rtf|epub/.test(m) || EXT.document.includes(ext)) return 'document';
  return 'other';
}
