// SPDX-License-Identifier: AGPL-3.0-only

// Resolve the next slot in local wall time. One-shot jobs avoid cron rounding,
// including half-hour windows and intervals that don't divide an hour.
const days = ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'];
const minutes = s => Number(s.slice(0, 2)) * 60 + Number(s.slice(3));

function clock (zone) {
  const format = new Intl.DateTimeFormat('sv-SE', {
    timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  });
  return sec => format.format(sec * 1000);
}

export const localDay = (sec, zone) => clock(zone)(sec).slice(0, 10);

export function nextMidnight (sec, zone) {
  const day = localDay(sec, zone);
  let t = (Math.floor(sec / 60) + 1) * 60;
  while (localDay(t + 3600, zone) === day) t += 3600;
  while (localDay(t, zone) === day) t += 60;
  return t;
}

export function nextRun (schedule, zone, after) {
  const local = clock(zone);
  const { activeHours, everyMinutes, days: allowed } = schedule;
  const from = activeHours ? minutes(activeHours.from) : 0;
  const to = activeHours ? minutes(activeHours.to) : 0;
  let t = (Math.ceil(after / 60) + everyMinutes) * 60;
  for (let n = 0; n < 8 * 1440;) {
    const stamp = local(t);
    const m = minutes(stamp.slice(-5));
    const overnight = from > to && m < to;
    const day = new Date(stamp.slice(0, 10)).getUTCDay();
    const rightDay = !allowed?.length || allowed.includes(days[(day + (overnight ? 6 : 0)) % 7]);
    if (rightDay && (from === to || (from < to ? m >= from && m < to : m >= from || overnight))) return t;
    // Never jump over the start of a window or a local clock change.
    const delta = Math.min(60 - m % 60, (from - m + 1440) % 1440 || 60);
    n += delta;
    t += delta * 60;
  }
  throw new RangeError('No upcoming time in this schedule');
}
