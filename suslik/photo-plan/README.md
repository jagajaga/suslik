# Photo geometry

Use this offline diagnostic to check whether ordinary upright photos support a
partial top-down drawing. Supply overlapping views taken from different positions.
Keep measured plans and source images alongside the drawing. A cluster of views
of one wall says little about the shape of the rest of the building.

## Run on a CPU worker

Use a private working directory and an isolated Python 3.12 environment. The
first argument must contain 3 to 64 decodable upright JPEG or PNG photographs
with unique names. Use numbered copies for privacy. The second argument must be
a new directory. Limit the worker's memory and runtime when processing external
images. The tool uses up to four CPU threads. It makes no network requests.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install pycolmap==4.2.1 numpy==2.5.5
.venv/bin/python reconstruct.py photos output
.venv/bin/python check.py
node check-svg.cjs output/plan.svg
```

The optional SVG check uses Chromium and Playwright installed on the worker.
The Python checks generate photos of a known right angle, recover both surfaces,
check floor rejection and exercise the no-overlap path.

## Read the result

- Read `plan.json` only after a successful exit. Its `status` is `partial` if any
  model supports a vertical surface candidate and `insufficient` otherwise.
  Neither state establishes an enclosed footprint. Never infer distances in
  metres from unscaled coordinates. Preserve all warnings.
- `components` groups photos by two-view overlap. Each `pairs` row records
  two filenames, the geometric inlier count and COLMAP's classification.
  Planar and panoramic matches can survive verification without usable depth.
- Each entry in `models` is a separate coordinate system. Never join these
  groups. The camera-down consensus estimates vertical, assuming upright
  images and limited tilt. The first registered view faces up on the page.
  Each camera has a position and a unit direction. Points need at least three
  views, four degrees of parallax and at most two pixels of mean error.
- The line fitter looks for vertical planes with support across both width
  and height, splitting large unsupported gaps. A cabinet or artwork may
  resemble a wall. Endpoints stop at the observations. They give no evidence
  for wall continuity beyond them or for positions of doors.
- `plan.svg` plots the relative geometry with one panel per usable model.
  It omits filenames and samples large point sets for display. Keep the
  JSON, feature database and sparse models private.

## Scheduled runs

On Linux amd64, build the image from this directory on a build host. Load
it alongside OpenClaw. Create a private directory named `photo-plan` under
the host's existing OpenClaw state directory, owned by uid 1000, mode 0700.
For example, with `STATE` set to the absolute path of that directory's parent

```sh
docker run -d --name suslik-photo-plan --restart unless-stopped \
  --network none --read-only --memory=2g --cpus=2 --pids-limit=96 \
  --cap-drop=ALL --security-opt=no-new-privileges --tmpfs /tmp:size=384m \
  -v "$STATE/photo-plan:/run/vision" suslik-photo-plan:local
```

OpenClaw uses `$HOME/.openclaw/photo-plan/plan.sock` or the explicit path in
`SUSLIK_PLAN_SOCKET`. The plugin can call this optional worker only on a saved
result in an authorized run. Pass `key` and `reconstruct: true` to
`suslik_agent_media`. The plugin verifies each page and resizes up to 20
images. Each numbered file corresponds to its one-based gallery position.
This operation does not count towards visual inspection. With fewer than
three usable photos or no worker, use the normal missing-evidence fallback.

The worker processes one request at a time in temporary storage and returns
geometry without source URLs or file contents. Stop it with
`docker rm -f suslik-photo-plan`. Remove the stale socket when retiring it.

See [dense geometry](LEARNED.md) for the optional MapAnything Apache worker.
