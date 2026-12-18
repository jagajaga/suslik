// SPDX-License-Identifier: AGPL-3.0-only

// The owner's current time zone (scripts/owner_zone.py decides it; the scheduler's morning jobs follow it).
// This side keeps what it is decided from: the zone each of the owner's devices reports in the X-Suslik-Time-Zone
// header, and the override he chooses in Settings ▸ Time zone. Both go to <data>/owner-zone/reports.json; the host
// writes its decision to current.json next to it, which GET /api/v1/settings/time-zone answers from.
import fs from 'node:fs';
import path from 'node:path';

export const HEADER = 'x-suslik-time-zone';
const REFRESH_S = 3600;            // a device still in the same zone is written again at most hourly (its "at")
const UNSET = new Set(['UTC', 'GMT', 'UCT', 'Universal', 'Zulu']);

/** An IANA region zone ("Area/City") this runtime knows; offsets, Etc/* and UTC say nothing about where he is. */
export function validZone (z) {
  if (typeof z !== 'string' || z.length > 64 || !/^[A-Za-z][A-Za-z0-9_+\-]*(\/[A-Za-z0-9_+\-]+){1,2}$/.test(z)) return false;
  if (z.startsWith('Etc/') || UNSET.has(z)) return false;
  try {
    new Intl.DateTimeFormat('en', { timeZone: z });   // eslint-disable-line no-new
    return true;
  } catch {
    return false;
  }
}

function readJson (file) {
  try {
    const v = JSON.parse(fs.readFileSync(file, 'utf8'));
    return v && typeof v === 'object' && !Array.isArray(v) ? v : {};
  } catch {
    return {};
  }
}

function writeJson (file, obj) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = path.join(path.dirname(file), `.${path.basename(file)}.${process.pid}.tmp`);
  fs.writeFileSync(tmp, JSON.stringify(obj, null, 1) + '\n');
  fs.renameSync(tmp, file);
}

export class OwnerZone {
  constructor ({ dir, fallback = 'UTC', now = () => Math.floor(Date.now() / 1000) }) {
    this.dir = dir;
    this.fallback = fallback;
    this.now = now;
    this.reportsFile = path.join(dir, 'reports.json');
    this.currentFile = path.join(dir, 'current.json');
    this.seen = new Map();          // device id -> {zone, at} last written, so a request costs no file read
  }

  reports () {
    const r = readJson(this.reportsFile);
    return { devices: r.devices && typeof r.devices === 'object' ? r.devices : {}, override: r.override || null };
  }

  /** A request of the owner's device said its zone. Written when it changed, or hourly to keep it fresh. */
  report (device, zone) {
    if (!device || device.user_id !== 1 || !validZone(zone)) return false;
    const now = this.now();
    const last = this.seen.get(device.id);
    if (last && last.zone === zone && now - last.at < REFRESH_S) return false;
    const r = this.reports();
    const prev = r.devices[device.id];
    const since = prev && prev.zone === zone ? (prev.since || prev.at || now) : now;
    r.devices[device.id] = { zone, name: String(device.name || '').slice(0, 80), since, at: now };
    try {
      writeJson(this.reportsFile, r);
    } catch {
      return false;                 // a full or read-only disk: the request itself goes on
    }
    this.seen.set(device.id, { zone, at: now });
    return true;
  }

  /** Forget a device's report (it was signed out). */
  forget (deviceId) {
    const r = this.reports();
    if (!(deviceId in r.devices)) return;
    delete r.devices[deviceId];
    this.seen.delete(deviceId);
    writeJson(this.reportsFile, r);
  }

  setOverride (zone, by) {
    if (zone != null && !validZone(zone)) throw Object.assign(new Error('Unknown time zone'), { statusCode: 400 });
    const r = this.reports();
    r.override = zone == null ? null : { zone, at: this.now(), by: String(by || '').slice(0, 80) };
    writeJson(this.reportsFile, r);
  }

  /** What the apps show: the host's decision, with his override applied at once (the host follows within a minute). */
  json () {
    const cur = readJson(this.currentFile);
    const dev = (d) => (d && typeof d === 'object' ? { id: d.id ?? null, name: String(d.name || '') } : null);
    const auto = cur.automatic && validZone(cur.automatic.zone)
      ? { zone: cur.automatic.zone, source: String(cur.automatic.source || 'server'), device: dev(cur.automatic.device), since: cur.automatic.since ?? null }
      : { zone: this.fallback, source: 'server', device: null, since: null };
    const ov = this.reports().override;
    const override = ov && validZone(ov.zone) ? ov.zone : null;
    const top = override
      ? { zone: override, source: 'manual', device: null, since: ov.at ?? null }
      : auto;
    return { ...top, override, automatic: { zone: auto.zone, source: auto.source, device: auto.device }, checkedAt: cur.checked_at ?? null };
  }
}

export function registerOwnerZone (api, ownerZone) {
  api.get('/api/v1/settings/time-zone', async () => ownerZone.json());
  api.put('/api/v1/settings/time-zone', async (req, reply) => {
    const b = req.body || {};
    if (!('override' in b) || (b.override !== null && typeof b.override !== 'string')) {
      return reply.code(400).send({ error: 'override must be a time zone like Area/City, or null' });
    }
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'Only the owner sets the time zone' });
    if (b.override !== null && !validZone(b.override)) return reply.code(400).send({ error: 'Unknown time zone' });
    ownerZone.setOverride(b.override, `app:${req.device.id}`);
    return ownerZone.json();
  });
}
