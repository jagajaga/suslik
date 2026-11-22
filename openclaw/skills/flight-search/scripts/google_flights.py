#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Search Google Flights via SerpApi."""
import argparse, json, urllib.request, urllib.parse, sys

def search(origin, dest, date, currency, one_way, api_key):
    params = {
        "engine": "google_flights",
        "departure_id": origin,
        "arrival_id": dest,
        "outbound_date": date,
        "currency": currency,
        "hl": "en",
        "type": "2" if one_way else "1",
        "api_key": api_key,
    }
    url = "https://serpapi.com/search?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r)

def fmt_dur(minutes):
    if not minutes: return "?"
    return f"{minutes//60}ч{minutes%60:02d}м"

def fmt_flight(f, source="Google"):
    price = f.get("price", "?")
    duration = fmt_dur(f.get("total_duration", 0))
    legs = f.get("flights", [])
    airlines = list(dict.fromkeys(leg.get("airline", "?") for leg in legs))
    stops = len(legs) - 1
    route_parts = []
    for i, leg in enumerate(legs):
        if i == 0:
            route_parts.append(leg.get("departure_airport", {}).get("id", "?"))
        route_parts.append(leg.get("arrival_airport", {}).get("id", "?"))
    route = "→".join(route_parts)
    layovers = f.get("layovers", [])
    layover_str = ", ".join(
        f"{l.get('name','?')} {fmt_dur(l.get('duration',0))}" for l in layovers
    )
    dep = legs[0].get("departure_airport", {}).get("time", "?") if legs else "?"
    arr = legs[-1].get("arrival_airport", {}).get("time", "?") if legs else "?"
    note = " ⚠ check direct" if any(a in ["Turkish Airlines", "Aeroflot", "S7 Airlines"] for a in airlines) and price != "?" and int(price) > 800 else ""
    return {
        "airlines": ", ".join(airlines),
        "route": route,
        "stops": stops,
        "dep": dep,
        "arr": arr,
        "duration": duration,
        "price": price,
        "layovers": layover_str,
        "source": source,
        "note": note,
    }

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="origin", required=True)
    ap.add_argument("--to", dest="dest", required=True)
    ap.add_argument("--dates", required=True, help="Comma-separated YYYY-MM-DD")
    ap.add_argument("--key", required=True)
    ap.add_argument("--currency", default="EUR")
    ap.add_argument("--one-way", action="store_true", default=True)
    args = ap.parse_args()

    dates = [d.strip() for d in args.dates.split(",")]
    all_results = []

    for date in dates:
        try:
            data = search(args.origin, args.dest, date, args.currency, args.one_way, args.key)
            if "error" in data:
                print(f"[{date}] ERROR: {data['error']}", file=sys.stderr)
                continue
            for section in ["best_flights", "other_flights"]:
                for f in data.get(section, []):
                    r = fmt_flight(f)
                    r["date"] = date
                    r["best"] = section == "best_flights"
                    all_results.append(r)
        except Exception as e:
            print(f"[{date}] ERROR: {e}", file=sys.stderr)

    # Sort by date, stops, price
    all_results.sort(key=lambda x: (x["date"], x["stops"], x["price"] if isinstance(x["price"], int) else 9999))

    current_date = None
    for r in all_results:
        if r["date"] != current_date:
            current_date = r["date"]
            print(f"\n{'='*70}")
            print(f"  {current_date}")
            print('='*70)
        star = "★" if r["best"] else " "
        print(f"{star} {r['airlines'][:28]:28s} | {r['route']:20s} | {r['stops']}ст | {r['dep']}→{r['arr']} | {r['duration']} | {r['price']}€{r['note']}")
        if r["layovers"]:
            print(f"  пересадки: {r['layovers']}")

if __name__ == "__main__":
    main()
