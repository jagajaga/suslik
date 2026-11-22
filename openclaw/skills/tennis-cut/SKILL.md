---
name: tennis-cut
description: "Cut a tennis video down to the racket hits: finds each hit by its sound and returns a highlight video with a short clip around every shot. Use when the user sends a tennis video and asks to cut, trim, make highlights, 'нарежь', 'обрежь теннис', 'tennis cut', or sends a tennis video with no text. Also takes a shared Google Photos link instead of a video (no size limit), and 'clip 700' / 'db -15' style tweaks for the next cut."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3", "ffmpeg", "ffprobe"] },
      },
  }
---

# tennis-cut

Turns a tennis session video into a highlight reel: every racket hit is found by its sound
(a sharp "pock" that jumps well above the sound just before it, so talking and crowd noise
are ignored and quiet phone recordings still work), and ±0.5 s of video around each hit is kept. Hits close together merge
into one continuous clip, so rallies play through.

## Run it

The user's video arrives as an inbound media file; use its local path. If the user pastes a
shared **Google Photos link** (`photos.app.goo.gl/...` or `photos.google.com/share/...`), pass
the link itself instead of a path: the script downloads the original video(s) straight from
Google - no 20 MB Telegram limit - and prints one JSON line per video in the link. Send each
reel back.

```bash
python3 /home/node/.openclaw/skills/tennis-cut/tennis_cut.py "<video path>"
```

It prints one JSON line, e.g.
`{"hits": 42, "clips": 31, "input_s": 612.0, "output_s": 38.5, "pad_ms": 500, "db": -12, "out": "/home/node/.openclaw/workspace/tennis-cut/<name>-highlights.mp4", "size_mb": 21.3, "fits": true}`

Then send `out` back to the user with the message tool (`filePath`), with a one-line caption:
hits found, length before → after, and the settings used (e.g. "🎾 168 hits · 10:52 → 2:31 · ±500 ms").

A long video takes a while to encode (roughly a minute per 10 minutes of input): tell the user
you are cutting it, and run it as a background exec if it would exceed the turn.

## Settings (the old userbot's /clip and /db, and the newer sensitivity knobs)

| User says | Flag | Meaning |
|---|---|---|
| "clip 700", "больше запаса", "longer clips" | `--pad-ms 700` | video kept either side of each hit, 100–5000 ms (default 500) |
| "more sensitive", "пропускает удары", "far side missing" | `--floor -36` (then `--jump 14`) | catch quieter / more distant hits (defaults -30 and 18) |
| "too many", "лишнее режет", "cuts on talking" | `--jump 22` (then `--floor -24`) | only sharper, louder hits |
| "db -12" (the old userbot's setting) | `--db -12` | the original fixed-loudness rule; only suits loud recordings |

Remember the user's last settings for this chat and reuse them on the next video unless they
change them. To try settings cheaply, `--dry-run` only counts hits without encoding.

## Results to handle

- `"hits": 0` (exit 1): nothing was sharp/loud enough - retry with `--floor -36 --jump 14`.
- Sanity-check the count: a rally has a hit about every 2 s, so a 10-minute session of steady
  play gives on the order of 100-250 hits. Far fewer usually means hits were missed (offer
  `--floor -36`); a reel much longer than the play suggests talking was caught (`--jump 22`).
- `"error"` about no sound track (exit 2): hits are found by sound, so a silent video cannot be cut;
  say so.
- `"fits": false`: even shrunk to 480p the reel is over the upload limit - offer a higher `--db`
  (fewer hits) or a shorter `--pad-ms`.
- An `"error"` starting "could not download" / "no video found in the link" (exit 3): the link is
  not shared publicly or holds no video - ask the user to open the item in Google Photos →
  Share → Create link, and paste that.
- Telegram bots can only download videos up to 20 MB unless the self-hosted Bot API server is
  enabled. If the inbound video is missing or the download failed because of size, tell the user
  plainly that the video is too big for the bot to receive, and suggest sharing it as a Google
  Photos link instead (Google Photos → Share → Create link).
