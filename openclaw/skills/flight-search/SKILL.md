---
name: "flight-search"
description: "Search flights via Google Flights (SerpApi) + Aviasales (Travelpayouts), compare live prices and cache prices for a route and date range."
status: proposal
version: "v1"
date: "2026-07-12T23:07:07.538Z"
user-invocable: true
metadata:
  openclaw:
    requires:
      bins: [python3]
---

# flight-search

Search and compare flights from two sources:
- **Google Flights** (via SerpApi) — live prices, all airlines
- **Aviasales/Travelpayouts** — cache prices, useful for calendar/cheapest-day views

## Credentials

Stored in gateway secrets or user provides inline:
- `SERPAPI_KEY` — SerpApi API key (serpapi.com, 100 free/mo)
- `TRAVELPAYOUTS_TOKEN` — Travelpayouts partner token (travelpayouts.com)

Check env first: `env | grep -E "SERPAPI|TRAVELPAYOUTS"`. If missing, ask user.

## Commands

```bash
# Google Flights — live search, one or more dates
python3 /home/node/.openclaw/skills/flight-search/scripts/google_flights.py \
    --from LIS --to ATH \
    --dates 2027-03-15,2027-03-16,2027-03-17 \
    --key $SERPAPI_KEY \
    [--currency EUR] [--one-way]

# Aviasales — calendar (cheapest per day, current month)
python3 /home/node/.openclaw/skills/flight-search/scripts/aviasales.py \
    --from LIS --to ATH \
    --month 2027-03 \
    --token $TRAVELPAYOUTS_TOKEN \
    [--currency eur]

# Aviasales — specific dates (v3 cache)
python3 /home/node/.openclaw/skills/flight-search/scripts/aviasales.py \
    --from LIS --to ATH \
    --dates 2027-03-15,2027-03-16,2027-03-17 \
    --token $TRAVELPAYOUTS_TOKEN \
    [--currency eur]
```

## Workflow

1. Check env for credentials; ask user if missing.
2. Run Google Flights first — live, authoritative. Show best_flights + other_flights sorted by (stops, price).
3. Run Aviasales calendar to catch any cheaper cached options or see the full month spread.
4. Merge: flag options only in one source; highlight discrepancies.
5. Present: grouped by date → sorted by stops → then price. Include departure time, route (via airports), layover duration, total duration, price.
6. Note if TK or other major carriers appear only at inflated prices (GDS markup vs. direct booking).

## Output format

```
DATE        AIRLINE              ROUTE              STOPS  DEP→ARR        DUR      PRICE
2027-03-16  Carrier A            LIS→MUC→ATH        1      07:05→16:40   7ч35м    214€  [Google]
2027-03-16  Carrier B            LIS→FCO→ATH        1      12:20→20:55   6ч35м    268€  [Google]
2027-03-16  Turkish Airlines     LIS→IST→ATH        1      14:10→01:05   8ч55м    790€  [Google] ⚠ check direct
```

For Turkish Airlines and other flag carriers showing high GDS prices: note "check direct at turkishairlines.com".

## Safety rules

- Never store API keys in files; pass via env or inline arg only.
- Each Google Flights search = 1 SerpApi credit. For 3 dates = 3 credits. Warn user before running many dates.
- Aviasales is cache-only — results may be stale (48h). Always run Google Flights for current prices.
- Do not book tickets — only search and present.