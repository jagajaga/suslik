# Google Maps Timeline

Not a module: three scripts you run by hand after downloading your location history.

**State: experimental.** The scripts run in the install test on a small synthetic export in
both formats. They were written against one person's export; Google has changed these
formats several times, and yours may hold shapes the scripts have not seen.

1. https://takeout.google.com > select **Location History (Timeline)** > download. Newer
   accounts keep Timeline on the phone: Google Maps > Your timeline > settings > export
   (`Timeline.json`).
2. Put the result under `DATA_DIR/maps-takeout/`: the old format extracted to
   `extracted/.../Semantic Location History/<year>/<month>.json` (and `Records.json`, if the
   archive has one, anywhere under `extracted/`), the new one as `Timeline.json`. Both may be
   present.
3. Run, inside the scheduler container (it has Python and the directories mounted):

```
docker exec <project>-scheduler-1 python3 scripts/maps_timeline.py   # places, trips, countries, flights -> vault/Maps/Timeline/
docker exec <project>-scheduler-1 python3 scripts/maps_days.py       # one record per day -> vault/Maps/Timeline/data/
docker exec <project>-scheduler-1 python3 scripts/maps_tracks.py     # movement tracks into those records
```

`maps_tracks.py` reads `Records.json` whole when the `ijson` package is not installed, which
needs about ten times the file's size in memory; a 1 GB file will not fit on a small machine.
Run that script on a bigger machine with `pip install ijson`, or skip it: the first two
scripts give places, days and simplified routes without it.

They only read the export and write notes; nothing is sent anywhere. Location history is
about as sensitive as data gets: the notes land in the vault, which the assistant reads and
(with module `sync`) your devices receive.

## Into the knowledge graph (newer exports, automatically)

Google Takeout no longer includes Timeline; newer data exists only as the phone's export. Send
that `Timeline.json` to the assistant (any chat, or the phone app) or drop it into
`DATA_DIR/maps-takeout/inbox/`, and `maps-graph-incremental.sh` (systemd `maps-graph.path` on the
upload, `maps-graph.timer` every 15 min; job `maps-graph` in `config/jobs.toml`) does the rest:

1. `scripts/maps_upload.py scan` merges every new export into
   `DATA_DIR/maps-takeout/merged-timeline.json`. Visits are matched by instant, since each export
   renders times in the phone's current zone: one already there is skipped, one the older export
   cut off is completed, one overlapping an existing visit by more than half is skipped. New
   segments are written in their local time. The previous file is kept as
   `merged-timeline.json.bak-<time>`, the raw export gzipped under `device-exports/`, every upload
   in `uploads.json` (by sha256, so a second copy is merged once). Countries of places the old
   Takeout never labelled go to `countries.json`, from the assistant's own geocode cache, else
   Nominatim.
2. `graphiti-feeder/maps_feeder.py --ingest` (compose service `maps-feeder`) sends one episode
   per stay to the `location` namespace. Days already inside an ingested stay are left out, so a
   stay that continues past the last import starts a new one the next day. It waits for the
   other feeders' lock, keeps out of the 13:00 Telegram run, and stops at
   `MAPS_GRAPH_DAILY_MAX_COST` (USD/day, default 5); the rest goes on the next run.
3. `data/maps-graph/status.json` tells the Data Health card the data's real end, the last export
   and when it reached the graph. The card has no age limit (the data is as new as the last
   export); it and the health check (`maps-graph:unprocessed`) complain only when an export has
   waited more than 6 h.

Dry run: `docker-compose --profile feeder run --rm maps-feeder` (episodes and cost, sends nothing).

## Checked by the install test

A synthetic export with both formats (two visits and a flight in the old format, a visit, a
cycling activity and a path in the new one, raw points for both): the three scripts run in the
scheduler container; the place names, the two countries and the flight are in the notes; the
per-day files exist for both formats and carry a track from each raw source.

**Not checked:** a real export. Countries are recognised from the address text with a
built-in table of country names; an address the table does not cover lands under a wrong or
unknown country. If the notes look wrong for your export, that is the place to look
(`scripts/maps_timeline.py`).
