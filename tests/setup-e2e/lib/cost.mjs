// SPDX-License-Identifier: AGPL-3.0-only
// The worst-case cost of a run, checked against a cap before anything is created.

export class CostCapExceeded extends Error {
  constructor(message) {
    super(message);
    this.name = 'CostCapExceeded';
  }
}

const nonNegative = (v) => typeof v === 'number' && Number.isFinite(v) && v >= 0;

// Hetzner bills per started hour: server (gross hourly price at the location) plus its IPv4.
// Invalid input throws: the estimate must never be NaN, which no cap comparison would catch.
export function worstCaseEur({serverType, location, ipv4HourlyEur, servers, hours}) {
  if (!nonNegative(ipv4HourlyEur)) throw new Error(`invalid ipv4HourlyEur: ${ipv4HourlyEur}`);
  if (!nonNegative(hours)) throw new Error(`invalid hours: ${hours}`);
  if (!Number.isInteger(servers) || servers < 1) throw new Error(`invalid servers: ${servers}`);
  const price = serverType?.prices?.find((p) => p.location === location);
  if (!price) throw new Error(`no price for location ${location} on this server type`);
  const gross = Number(price.price_hourly?.gross);
  if (!nonNegative(gross)) throw new Error(`invalid hourly price for ${location}: ${price.price_hourly?.gross}`);
  return servers * Math.ceil(hours) * (gross + ipv4HourlyEur);
}

// Fails closed: anything but a finite estimate at or under a finite cap throws.
export function enforceCap(estimateEur, capEur) {
  if (!(Number.isFinite(estimateEur) && Number.isFinite(capEur) && estimateEur <= capEur)) {
    throw new CostCapExceeded(`worst case ${estimateEur} EUR is not within the cap of ${capEur} EUR`);
  }
}
