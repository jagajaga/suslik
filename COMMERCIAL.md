# Commercial licences

suslik is published under the GNU Affero General Public License, version 3 only
(AGPL-3.0-only, [LICENSE](LICENSE)). Its copyright holder, Arseniy Seroka (@jagajaga), also sells
**commercial licences** to the same code for anyone whose use does not fit the AGPL's terms.
This is the usual dual-licensing model: the public licence and the commercial one cover the
same code; you choose one.

> **Not legal advice, and not the agreement itself.** This page describes what a commercial
> licence is meant to cover. The binding terms are in the written agreement you sign with the
> copyright holder, and that agreement is to be drafted and reviewed by a lawyer before it is
> offered. Where this page and a signed agreement differ, the agreement applies.

## You do not need one when

- you run the software for yourself, your family or your organisation, modified or not, and
  either nobody else interacts with it over a network or you offer those users the source of
  your modified version (AGPL §13);
- you redistribute it, modified or not, under the AGPL with its source.

Personal, self-hosted use — what this project is built for — never needs a commercial licence.

## What a commercial licence is for

- **Keeping modifications private.** Changes you make need not be published or offered to
  anyone, including users who reach your instance over a network.
- **Embedding in a closed product.** Shipping this code, or code derived from it, inside a
  product or service whose own source you do not release under the AGPL.
- **Hosting for others without the source offer.** Running it as a service for customers
  without AGPL §13's duty to offer them the corresponding source.
- **Support and assurances.** Where the agreement says so: support, help with installation
  and upgrades, and the warranty and liability terms the AGPL excludes.

What is in a particular licence (number of instances, users, term, support level, price) is
agreed case by case.

## What a commercial licence does not cover

The copyright holder can license only what they own (or were licensed to relicense under
[CLA.md](CLA.md)). **Third-party software keeps its own licence** under any agreement with
the copyright holder; [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) lists all of it. The
parts that matter most for a commercial user:

| Component | Licence | How this project uses it | What it means for a commercial user |
|---|---|---|---|
| `tdl` (Telegram export tool) | AGPL-3.0 | a separate program the build downloads and the `telegram` module runs; not linked into this project's code | stays AGPL. Running it unmodified as a separate program is allowed; if you modify it or ship it, its AGPL terms apply to it. Or leave the `telegram` module off |
| LiveSync bridge (`livesync-bridge`) | **none declared** by its author | the `sync` module builds it from upstream and applies a small patch | no licence can be granted for it by anyone but its author; see `docs/modules/sync.md`. Leave `sync` off unless upstream licenses it |
| `wa-crypt-tools` | GPL-3.0-or-later | a dependency of `wabdd`, which the `whatsapp` module's importer imports; they run as one program in the importer's container | stays GPL. The importer scripts that import `wabdd` form one program with it when they run; a commercial user who distributes the `whatsapp` module must do so under the GPL's terms, or leave the module off |
| Memgraph Community (the graph database) | Business Source License 1.1 | a separate database service, reached over the network; pulled from its publisher, never modified | not open source: production use is granted for your own internal purposes only, not for distributing it or offering it to third parties as a service. A hosted offering needs a licence from Memgraph (memgraph.com/legal); no agreement with this project's copyright holder covers it |
| OpenClaw gateway | MIT | base of the gateway image | keep its notice |
| Graphiti MCP server and `graphiti-core` | Apache-2.0 | a service and the feeders, built with a Memgraph driver patched in (`graphiti/memgraph`) | keep its notices; the patch is this project's |
| CouchDB, Caddy, Authelia, Docker CLI | Apache-2.0 | services, or programs in an image | keep their notices |
| Tailscale client, restic | BSD-3-Clause, BSD-2-Clause | a service and a host program | keep their notices |
| Other Python packages, all Go modules | MIT, BSD, Apache-2.0, ISC, PSF, MPL-2.0 (none GPL or AGPL) | linked into this project's containers and the two Go helpers | keep their notices; MPL-2.0 files (`certifi`, `jinxed`, `tqdm`) stay under MPL |
| Debian packages in the images (Chromium, git, rsync, 7-Zip, ...) | their own, GPL among them | separate programs inside the images | unaffected; ship their source offer if you redistribute the images |

The two Go helpers of the Telegram backup (`telegram-backup/tools/getmedia`, `getcontacts`)
are this project's own code over MIT- and BSD-licensed libraries only, so a commercial
licence covers them. They read the session that `tdl` writes; they do not contain or link
`tdl`.

The services this project talks to (Telegram, model providers, Google, ...) have terms of
service of their own; a commercial licence from the copyright holder changes nothing about
them.

## Contributions from others

Code contributed by others is covered by a commercial licence only because each contributor
signed [CLA.md](CLA.md), which lets the copyright holder license their contribution under
other terms as well. A contribution without a signed agreement is not merged.

## Contact

a@jagajaga.me
<!-- MAINTAINER: replace with the address or form for licence enquiries before publishing. -->

Please say what you want to do with the software, roughly how many installations and users,
and whether you need support.
