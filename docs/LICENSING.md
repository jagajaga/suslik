# Licensing: the decision, what the project depends on, and what that allows

**This is an engineering inventory, not legal advice.** It was compiled from the tree itself
(Dockerfiles, `stack/compose.yml`, the lock files, `go.mod`) and from the licence each
upstream declares, and last checked on 2026-10-14. Licences change between versions; the
generated list [THIRD_PARTY_LICENSES.md](../THIRD_PARTY_LICENSES.md) is the current one.
Have a lawyer read the result before money depends on it.

## The decision

suslik is licensed under the **GNU Affero General Public License, version 3 only**
(`AGPL-3.0-only`, [LICENSE](../LICENSE)), and its copyright holder also sells **commercial
licences** to the same code ([COMMERCIAL.md](../COMMERCIAL.md)): dual licensing.

- Copyright and licence of every file are declared once in [REUSE.toml](../REUSE.toml)
  ([REUSE](https://reuse.software) 3.3); source files carry an SPDX licence identifier line
  and no names. `make reuse` runs the REUSE linter on the exported tree; `scripts/spdx.py`
  and `tests/test_reuse.py` check the lines and the metadata on every test run.
- [NOTICE](../NOTICE) states the copyright and points to the licence, the commercial terms and
  the third-party list.
- Outside contributions need the contributor licence agreement [CLA.md](../CLA.md), which
  lets the copyright holder license them commercially as well; a DCO sign-off is not enough
  ([CONTRIBUTING.md](../CONTRIBUTING.md)). The check that collects signatures is in
  `.github/workflows/cla.yml`, dormant until the public repository switches it on.
- The AGPL's network clause (§13): a user who reaches a modified instance over a network must
  be offered its source. For an unmodified installation the public repository is that source.

Why this model: it is open source in the OSI sense, the personal self-hosted use the project
is built for is unaffected by copyleft, and anyone who wants to keep changes private or host
it for others without the source offer can buy an exemption. The commercial licence can only
cover code the copyright holder owns, which is what the blockers below were about.

## Blockers, and where each stands

1. **The LiveSync bridge (upstream has no licence) — prepared, not resolved.**
   `vrtmrz/livesync-bridge` has no `LICENSE` file and GitHub reports none (checked
   2026-10-14). Its siblings (obsidian-livesync, livesync-commonlib, which the bridge includes
   as a submodule, and most of the author's projects) are MIT, which is probably the author's
   intent, but intent is not a grant.
   - Done: the two layers of local change (a 487-line patch that also reformatted `Hub.ts`,
     and a full 389-line copy of `PeerStorage.ts`) are now one patch,
     `stack/sync/bridge/bridge.patch`, with one line of context per change and no
     reformatting: 364 added lines, 35 replaced upstream lines, 62 context lines. The build
     result is checked file by file (`patched.sha256`); for `Hub.ts` the old and new results
     are identical after `deno fmt`, the other four files byte for byte.
   - **The patch is still a derivative that quotes upstream** (the context and replaced lines,
     about a hundred, plus a few upstream statements it moves). So the module is marked
     "**requires upstream licence; build-from-source at your own discretion**": in the module
     table, in [modules/sync.md](modules/sync.md), and by the installer, which shows the
     notice and asks for confirmation when `sync` is switched on. Nothing of upstream is
     redistributed: the installer clones it on the user's machine. REUSE.toml marks the patch
     `AGPL-3.0-only AND LicenseRef-livesync-bridge-no-licence`.
   - Next: ask upstream for a licence (a request is drafted, not sent). With an MIT licence the
     notice goes and the patch keeps upstream's copyright line. Never publish a built bridge
     image while this stands.

2. **The AGPL `tdl` library in the Go helpers — resolved.** `getmedia` and `getcontacts`
   imported `github.com/iyear/tdl` and `tdl/core` (AGPL-3.0), which a commercial licence
   could not cover. They are rewritten against `gotd/td` (MIT) and `bbolt` (MIT) only:
   - the session `tdl` keeps is read and updated in place by this project's own reader
     (`telegram-backup/tools/*/session.go`), written from the storage format (one bbolt file
     per namespace, a bucket of the same name, keys `session` and `app`); no tdl code;
   - every module in either tool's `go.sum` (62) has a permissive licence — MIT 24,
     BSD-3-Clause 21, Apache-2.0 10, ISC 3, BSD-2-Clause 2, Apache-2.0 + MIT 2 — classified from
     each module's licence file; the 22 modules linked into the binaries (`go version -m`) are
     among them; no GPL or AGPL module remains (`tests/test_go_tools.py` and the Go table of
     `scripts/third-party-licenses.py` keep it so);
   - equivalence was proven on a real installation against copies of its live session: the
     old and the new `getcontacts` returned the same contact list, byte-identical output;
     the old and the new `getmedia` downloaded the same three photos from a fresh export,
     identical by sha256;
   - the build is reproducible (the same checksums twice, for amd64 and arm64), and the
     binaries are about 16 MB instead of 56 MB.
   `tdl` itself stays what it was: a separately downloaded program (pinned version and
   checksum) that the backup runs. That is aggregation, not linking; THIRD_PARTY_LICENSES.md
   and COMMERCIAL.md say so.

3. **The Telegram application id — resolved for the code.** The Go sources used Telegram
   Desktop's `api_id` and `api_hash`. Nothing is built in any more: the helpers present
   `TG_API_ID` and `TG_API_HASH`, which `./install module add telegram` asks for (each user
   registers their own at my.telegram.org; [modules/telegram.md](modules/telegram.md)). `tdl`
   still signs the session in under its own built-in application; whether Telegram accepts the
   helpers presenting a different id on that session has not been tried on a new account.

## Inventory

How a component is used decides what its licence asks of this project:

- **linked** — imported into this project's own code; its terms reach that code;
- **service** — a separate container or process spoken to over a network protocol or a
  command line; its terms stay with it;
- **in an image** — copied into an image this project builds; matters when images are published;
- **vendored** — its source is in this tree. Nothing third-party is vendored, apart from the
  upstream lines the bridge patch quotes and the single lines the two Python build-time
  patches match (`whatsapp-importer/patch_wabdd.py`, `patch_vcard.py`; REUSE.toml records
  their upstream licences, Apache-2.0 and MIT).

Every component, version and licence is in [THIRD_PARTY_LICENSES.md](../THIRD_PARTY_LICENSES.md),
generated by `scripts/third-party-licenses.py` from the lock files, `go.mod`, `scripts/pins.py`
and the Dockerfiles. A new dependency fails the tests until its licence has a row there. What
matters for the licence decision:

| Component | Licence | Use | AGPL edition | Commercial licence |
|---|---|---|---|---|
| Permissive packages, modules, images (MIT, BSD, ISC, Apache-2.0, PSF) | permissive | linked, service, in an image | fine, keep notices | fine, keep notices |
| `certifi`, `jinxed`, `tqdm` | MPL-2.0 | linked, unmodified | fine | fine; those files stay MPL |
| Memgraph Community (the graph) | BUSL-1.1 (source-available; Apache-2.0 four years after each release) | service, over Bolt; pulled from its publisher, unmodified | fine for your own internal use | **open question**: its grant allows production use only for internal purposes, not distributing it or offering it to third parties as a service. A hosted offering needs Memgraph's own licence (memgraph.com/legal) |
| `tdl` | AGPL-3.0 | separate program | fine | fine as a separate program; not covered by it |
| `pass-cli`, `bw` (module `logins`) | GPL-3.0 | separate programs the owner installs; not shipped | fine | fine as separate programs; not covered by it |
| `wa-crypt-tools` (through `wabdd`) | GPL-3.0-or-later | linked in the WhatsApp importer's container | fine | **not coverable**: the importer runs with it as one program. A commercial user distributing the `whatsapp` module does so under the GPL, or leaves it off |
| livesync-bridge | none | cloned and patched at build time | blocker 1 | blocker 1 |
| Debian packages in the images | their own (GPL among them) | separate programs | fine | fine |

The audit before the decision said no Python dependency was GPL: that missed
`wa-crypt-tools`, which `wabdd` pulls in. The generated list found it.

### Data and assets

| Item | Origin | State |
|---|---|---|
| `openclaw/skills/people-registry/people_names.py` (families of given names, RU and EN), the transliteration tables, stop-word lists, the country-name table in `scripts/maps_timeline.py` | written by hand for this project; no dataset was imported | this project's; *owner* to confirm no list was copied from a licensed source |
| The picture of Suslik: `suslik/assets/mascot.webp`, `suslik/assets/suslik-main.jpg` (the setup, pairing and landing pages, the main chat's picture) | the owner's photograph of himself: the person shown is the owner, Arseniy Seroka, the published author | not AGPL: all rights reserved by the owner, used here with his permission (confirmed 2026-12-01). REUSE.toml marks it `LicenseRef-Suslik-photo`; a fork that renames the product asks first or replaces it |
| Fonts, icons, JavaScript libraries, map tiles | none: the panels are single HTML pages with inline CSS and script, and load nothing from a CDN | — |

### Services reached over the network (terms of service, not licences)

Telegram Bot API and MTProto, Anthropic, OpenAI, DeepSeek, ElevenLabs, Google (Gmail,
Calendar, People; each installer creates their own OAuth client), Travelpayouts and SerpAPI
(the `flight-search` skill), osv.dev and the GitHub and Docker Hub APIs (update check), Let's
Encrypt. WhatsApp: the importer reads the user's own Drive backup with third-party tools;
that is outside WhatsApp's supported interfaces. None of this limits the licence; a
commercial offering should read each provider's terms.

## Published images

`./install` builds the project's images on the user's machine and pulls the rest from their
publishers, so by default this project distributes no third-party binary. If images are
published, each one is a distribution of everything inside it and needs the notices of
THIRD_PARTY_LICENSES.md in the image, and a source offer for the GPL and AGPL programs in it:

| Image | Contains besides this project's code | Before publishing |
|---|---|---|
| gateway | OpenClaw (MIT), Debian Chromium and fonts, the Tailscale CLI (BSD-3-Clause) | notices file |
| scheduler | Docker CLI and Compose (Apache-2.0), git, rsync, jq | notices file; source offer for the GPL packages |
| graph-tools, graph-ui, secrets-panel, media-proxy | Python packages (Apache-2.0, MIT, BSD, MPL-2.0); rclone (MIT) | notices file |
| telegram-backup | **tdl (AGPL-3.0)**, rclone, 7-Zip, the FastAPI stack, the two Go helpers | name tdl's version and source URL |
| livesync-bridge | livesync-bridge and its Deno dependencies | **do not publish** (blocker 1) |
| whatsapp-importer | wabdd (Apache-2.0, modified), whatsapp-chat-exporter (MIT, modified), **wa-crypt-tools (GPL-3.0+)** | notices stating the modifications; source offer for wa-crypt-tools |
| graphiti-feeder | the Graphiti image (Apache-2.0) plus `anthropic` | keep upstream's NOTICE |

## Decided

- The contact for commercial licence enquiries and for security reports is a@jagajaga.me
  (COMMERCIAL.md, SECURITY.md, NOTICE).

## Still for the owner to decide

- A lawyer's review of COMMERCIAL.md's scope, CLA.md, and the commercial agreement itself.
- Whether to send the licence request to livesync-bridge, and what to do if it is refused.
- Whether the `whatsapp` module is offered under commercial licences at all (wa-crypt-tools).
- A test of the Telegram helpers with a user's own application id on a new account.
