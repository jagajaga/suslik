# SPDX-License-Identifier: AGPL-3.0-only
"""Whether a country keeps one clock on a day: the day signer names his country beside his days (the `place` of a day
row, PROTOCOL.md §9) only where it does. Pure: no files, no clock."""
import datetime as dt
from zoneinfo import ZoneInfo


def one_clock(country: str, day: dt.date) -> bool:
    """Whether every zone of `country` in zone.tab shows the same time all through `day` (compared by UTC offset at
    each hour, not by name): naming the country beside his hours then tells no more than the country."""
    import proto as P
    tab, _ = P._zone_tab()
    zones = [ZoneInfo(z) for z, c in tab.items() if c == country]
    if not zones:
        return False
    base = dt.datetime.combine(day, dt.time(), dt.timezone.utc) - dt.timedelta(hours=14)
    for h in range(0, 24 + 28):
        t = base + dt.timedelta(hours=h)
        if len({t.astimezone(z).utcoffset() for z in zones}) > 1:
            return False
    return True
