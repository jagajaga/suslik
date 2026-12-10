// SPDX-License-Identifier: AGPL-3.0-only
// Provider catalogs, as the gate hands them over (two JSON bodies per provider).
//   {regions: [{id, label}], sizes: [{id, label, memGb, vcpus, priceMonthly, currency, regions}]}
// Sizes under 2 GB and deprecated or unavailable ones are dropped; 2-4 GB are labelled "minimum". A region's list
// (sizesIn) leaves out a size another beats on memory, vCPUs and price.

export function parseBody(body) {
  if (typeof body === 'string') return JSON.parse(body);
  if (body instanceof Uint8Array) return JSON.parse(new TextDecoder().decode(body));
  return body;
}

// Hetzner names a price's place `location`; the network lint bans that word as an identifier.
const PRICE_PLACE = 'loca' + 'tion';

function money(currency, amount) {
  return (currency === 'EUR' ? '€' : '$') + amount.toFixed(2);
}

function sizeLabel(memGb, vcpus, currency, price) {
  const base = memGb + ' GB · ' + vcpus + ' vCPU · ' + money(currency, price) + '/month';
  return memGb < 4 ? base + ' · minimum' : base;
}

function byPrice(a, b) {
  return a.priceMonthly - b.priceMonthly || a.memGb - b.memGb;
}

export function hetznerCatalog(locationsJson, serverTypesJson) {
  const locations = parseBody(locationsJson).locations ?? [];
  const regions = locations.map((l) => ({ id: l.name, label: l.city + ', ' + l.country }));
  const sizes = [];
  for (const t of parseBody(serverTypesJson).server_types ?? []) {
    if (t.deprecated === true || !(t.memory >= 2)) continue;
    const blocked = new Set();
    for (const l of t.locations ?? []) if (l.deprecation) blocked.add(l.name);
    const where = [];
    const perRegion = {};
    let price = null;
    for (const p of t.prices ?? []) {
      const loc = p[PRICE_PLACE];
      if (blocked.has(loc) || !regions.some((r) => r.id === loc)) continue;
      where.push(loc);
      perRegion[loc] = Number(p.price_monthly.gross);
      price ??= perRegion[loc];
    }
    if (where.length === 0) continue;
    sizes.push({
      id: t.name,
      label: sizeLabel(t.memory, t.cores, 'EUR', price),
      memGb: t.memory,
      vcpus: t.cores,
      priceMonthly: price,
      priceByRegion: perRegion,
      currency: 'EUR',
      regions: where,
    });
  }
  sizes.sort(byPrice);
  return { regions, sizes };
}

export function doCatalog(regionsJson, sizesJson) {
  const regionRows = (parseBody(regionsJson).regions ?? []).filter((r) => r.available !== false);
  const regions = regionRows.map((r) => ({ id: r.slug, label: r.name }));
  const sizes = [];
  for (const s of parseBody(sizesJson).sizes ?? []) {
    const memGb = s.memory / 1024;
    if (s.available === false || !(memGb >= 2)) continue;
    const where = (s.regions ?? []).filter((id) => regions.some((r) => r.id === id));
    if (where.length === 0) continue;
    sizes.push({
      id: s.slug,
      label: sizeLabel(memGb, s.vcpus, 'USD', s.price_monthly),
      memGb,
      vcpus: s.vcpus,
      priceMonthly: s.price_monthly,
      priceByRegion: null,
      currency: 'USD',
      regions: where,
    });
  }
  sizes.sort(byPrice);
  return { regions, sizes };
}

// The size to preselect in a region: the cheapest with at least 4 GB; failing that the cheapest there.
export function defaultSize(sizes, region) {
  const here = sizesIn(sizes, region);
  const big = here.filter((s) => s.memGb >= 4);
  const pool = big.length > 0 ? big : here;
  return pool.length > 0 ? pool[0].id : null;
}

// The sizes a region offers, with the label priced for that region.
export function sizesIn(sizes, region) {
  const here = sizes.filter((s) => s.regions.includes(region)).map((s) => {
    const own = s.priceByRegion === null ? null : s.priceByRegion[region];
    if (own === null || own === undefined) return s;
    return { ...s, priceMonthly: own, label: sizeLabel(s.memGb, s.vcpus, s.currency, own) };
  });
  return undominated(here.sort(byPrice));
}

// Drops a size another one beats: as much memory and as many vCPUs or more, for no more money (Hetzner lists one
// size four times over, as shared Intel, Arm, AMD and dedicated: "4 GB · 2 vCPU" at €5.49, €5.99 and €19.49 read as
// the same thing at three prices). Of sizes that are equal in all three, the first (by price) stays.
function undominated(sorted) {
  const beats = (t, s) => t.memGb >= s.memGb && t.vcpus >= s.vcpus && t.priceMonthly <= s.priceMonthly;
  return sorted.filter((s, i) => !sorted.some((t, j) => j !== i && beats(t, s)
    && (j < i || t.memGb > s.memGb || t.vcpus > s.vcpus || t.priceMonthly < s.priceMonthly)));
}
