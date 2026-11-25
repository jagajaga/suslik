#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Search Aviasales/Travelpayouts price cache."""
import argparse, json, os, time, urllib.request, sys

# Airline names by IATA code from Travelpayouts' own reference data (every airline, kept up to date by
# them), cached for a week; without it the code is shown.
AIRLINES_URL = "https://api.travelpayouts.com/data/en/airlines.json"
AIRLINES_CACHE = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "flight-search",
                              "airlines.json")


def airlines() -> dict:
    try:
        if time.time() - os.path.getmtime(AIRLINES_CACHE) < 7 * 86400:
            with open(AIRLINES_CACHE, encoding="utf-8") as f:
                return json.load(f)
    except (OSError, ValueError):
        pass
    try:
        with urllib.request.urlopen(AIRLINES_URL, timeout=15) as r:
            names = {a["code"]: a.get("name") or a["code"] for a in json.load(r) if a.get("code")}
        os.makedirs(os.path.dirname(AIRLINES_CACHE), exist_ok=True)
        with open(AIRLINES_CACHE, "w", encoding="utf-8") as f:
            json.dump(names, f)
        return names
    except (OSError, ValueError, KeyError, TypeError):
        return {}


AIRLINES: dict = {}

def fetch(url, token):
    req = urllib.request.Request(url, headers={"x-access-token": token})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)

def fmt_dur(minutes):
    if not minutes: return "?"
    return f"{minutes//60}ч{minutes%60:02d}м"

def main():
    AIRLINES.update(airlines())
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="origin", required=True)
    ap.add_argument("--to", dest="dest", required=True)
    ap.add_argument("--token", required=True)
    ap.add_argument("--currency", default="eur")
    ap.add_argument("--month", help="YYYY-MM for calendar view")
    ap.add_argument("--dates", help="Comma-separated YYYY-MM-DD for v3 cache")
    args = ap.parse_args()

    if args.month:
        # v1/prices/calendar — cheapest per day
        print(f"\n── Aviasales calendar {args.origin}→{args.dest} {args.month} (cache) ──")
        url = (f"https://api.travelpayouts.com/v1/prices/calendar"
               f"?origin={args.origin}&destination={args.dest}"
               f"&depart_date={args.month}&currency={args.currency}&unique=false")
        d = fetch(url, args.token)
        results = []
        for k, t in d.get("data", {}).items():
            dep = t.get("departure_at", "?")[:10]
            if args.month and not dep.startswith(args.month[:7]):
                continue  # filter to requested month
            airline = AIRLINES.get(t.get("airline", "?"), t.get("airline", "?"))
            price = t.get("price", "?")
            results.append((dep, airline, price))
        results.sort()
        for dep, airline, price in results:
            print(f"  {dep}  {airline:22s}  {price}€")

    if args.dates:
        import re
        print(f"\n── Aviasales v3 cache {args.origin}→{args.dest} (live cache 48h) ──")
        for date in [d.strip() for d in args.dates.split(",")]:
            url = (f"https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
                   f"?origin={args.origin}&destination={args.dest}&departure_at={date}"
                   f"&one_way=true&currency={args.currency}&limit=50&sorting=price&token={args.token}")
            # v3 uses token as query param, not header
            with urllib.request.urlopen(url, timeout=15) as r:
                d = json.load(r)
            flights = d.get("data", [])
            if not flights:
                print(f"  {date}: no cache data")
                continue
            print(f"  --- {date} ---")
            for t in flights:
                airline = AIRLINES.get(t.get("airline", "?"), t.get("airline", "?"))
                dep = t.get("departure_at", "?")[:16].replace("T", " ")
                tr = t.get("transfers", 0)
                dur = fmt_dur(t.get("duration_to", 0))
                price = t.get("price", "?")
                link = t.get("link", "")
                m = re.search(re.escape(args.origin) + r'([A-Z]{3,})' + re.escape(args.dest), link)
                route = f"{args.origin}→{args.dest}"
                if m:
                    s = m.group(1)
                    via = [s[i:i+3] for i in range(0, len(s), 3)]
                    route = "→".join([args.origin] + via + [args.dest])
                print(f"    {dep} | {airline:22s} | {route:22s} | {tr}ст | {dur} | {price}€")

if __name__ == "__main__":
    main()
