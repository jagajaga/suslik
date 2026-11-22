// SPDX-License-Identifier: AGPL-3.0-only

// The bot's transcript rows as OpenClaw stored them (its agent database, mounted read-only at /oc-agent).
// chat.history and session.message show a reply's display form: when OpenClaw cannot make an attachment of a file
// the bot named (MEDIA:/home/node/.openclaw/workspace/x.js -> attachment_error unsupported-format) the display form
// keeps only the file's name, while the stored row still has the directive and openclawDelivery.mediaUrls.
// Seen in a real chat: the path was only here.
import zlib from 'node:zlib';
import { DatabaseSync } from 'node:sqlite';

export class RawTranscript {
  constructor ({ file, log = () => {} }) {
    this.file = file;
    this.log = log;
    /** Stored rows never change once written: kept by event id (a resync reads the same rows again). */
    this.cache = new Map();
  }

  /** The stored message of a transcript event id (`__openclaw.id`), or null. Opened per call: it is rarely needed. */
  message (eventId) {
    if (!this.file || !eventId) return null;
    if (this.cache.has(String(eventId))) return this.cache.get(String(eventId));
    let db;
    try {
      db = new DatabaseSync(this.file, { readOnly: true });
      const at = db.prepare('SELECT session_id, seq FROM transcript_event_identities WHERE event_id = ?').get(String(eventId));
      if (!at) return null;
      const ev = db.prepare('SELECT event_json, event_zstd FROM transcript_events WHERE session_id = ? AND seq = ?').get(at.session_id, at.seq);
      if (!ev) return null;
      const json = ev.event_json || (ev.event_zstd ? zlib.zstdDecompressSync(Buffer.from(ev.event_zstd)).toString('utf8') : '');
      const message = json ? JSON.parse(json)?.message || null : null;
      if (message) {
        if (this.cache.size >= 500) this.cache.delete(this.cache.keys().next().value);
        this.cache.set(String(eventId), message);
      }
      return message;
    } catch (e) {
      this.log(`transcript: event ${eventId}: ${e.message}`);
      return null;
    } finally {
      try { db?.close(); } catch { /* closed */ }
    }
  }
}
