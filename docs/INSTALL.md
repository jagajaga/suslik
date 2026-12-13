# Installing

From an empty Linux machine to an assistant that answers you in the Suslik apps and, if you
want, on Telegram. This is the installer by hand; the setup page does the same unattended
([ARCHITECTURE.md](ARCHITECTURE.md#setup-flow)). Design and reasons: [PACKAGING.md](PACKAGING.md).
Risks: [SECURITY.md](SECURITY.md).

## 1. What you need

| | |
|---|---|
| Machine | Linux x86-64. 4 GB RAM and 20 GB free disk are comfortable for the core; 2 GB starts (the installer then leaves the assistant's browser out and sets the graph database small) |
| Software | Docker 24+ with the Compose v2.20+ plugin, Python 3.9+, git, bash |
| User | the user with id 1000 (the first user on most systems) in the `docker` group, or root. The assistant's container works as user 1000 and must own its files; as root the installer hands the checkout and the data directories to that user |
| Telegram (optional) | a bot token: message @BotFather, `/newbot`, copy the token. Without one you use the Suslik apps only |
| Model | one of: a paid API key from Anthropic or OpenAI (billed by use), or a Claude Pro or Max subscription (sign in from the setup page). On the subscription the assistant and graph memory run on it: what the assistant saves while you chat and the memory import, under one share of the week. An optional OpenAI key moves those chat saves to OpenAI (a few cents; they then take nothing from the week and never wait for its reset) and adds chat pictures. With an Anthropic key you also get the proactive jobs' written briefs (without it they send plain facts) and the people panel's nickname suggestions. The knowledge graph needs about 3.8 GB of memory (a 4 GB machine) for its embedder, which runs on this machine (the README says which key does what) |

```
git clone <repository> suslik && cd suslik
./install check
```

`check` prints Docker and Compose versions, memory, free disk and the graph database sizing it would
choose, and names anything missing.

## 2. Day one: the core

```
./install
```

It asks:

| Question | Notes |
|---|---|
| Directory for the vault and all data | default: `<checkout>-data` next to the checkout. The vault becomes `<dir>/vault`, everything else `<dir>/data` |
| Your name as it appears on your own messages | from this it derives the five name lists the importers use to recognise you (graph forms, nicknames, mail display names, aliases, mention words), in Latin and Cyrillic, and shows each for editing |
| Nicknames (optional) | added to the lists |
| Time zone | detected; job schedules and quiet hours use it |
| Telegram bot token (optional) | typed hidden; empty for no Telegram |
| Your numeric Telegram id | only with a bot token: leave empty and it waits for you to message the bot, then shows the sender's id |
| Anthropic key, OpenAI key | typed hidden; either may be empty (see above) |
| Start the web panel? | module `auth` in local mode; yes by default |

Then it writes `config/instance.env` and `secrets.env` (mode 600), generates the passwords
and per-service secret files, renders the gateway and proxy config, builds five images,
pulls the rest, starts the stack, waits until every service reports healthy, and prints
what to do next.

**Talk to it.** With Telegram, send your bot a message; it answers only the id you gave. For the
Suslik apps, add the `suslik` module and pair an app ([modules/suslik.md](modules/suslik.md)).

If the web panel is on: `http://127.0.0.1:8080/secure/bot/admin/` on the server, or from
your laptop through `ssh -L 8080:127.0.0.1:8080 <server>`. The login is in
`state/auth/initial-password.txt`; store it and delete the file. (Domain mode later writes
the portal's login to `state/auth/initial-password-portal.txt`.)

What exists now: the assistant, an empty vault it can write notes into and search, the
knowledge graph and its tools, a scheduler running the core jobs (health monitor with
Telegram alerts, hourly vault snapshots, update check, people linking), and the socket
proxy. Nothing is reachable from the network.

### Without questions

```
cp config/install.answers.example.env /root/answers.env    # fill it in; it holds secrets
./install --answers /root/answers.env
```

The file takes the answers above, any key of `config/instance.env` to override a choice,
and any secret (names ending in `_KEY`, `_TOKEN`, `_SECRET`, `_PASSWORD`). `START=no` writes
the configuration without starting anything.

### Running it again

`./install` is safe to repeat: existing answers are the defaults, generated passwords and
the gateway config are kept, unchanged containers are not recreated. Use it after `git pull`
or to change an answer.

### A local model instead of a provider

Advanced, by hand only: the setup page and the apps assume a provider's key.

```
BOT_MODEL=local/<model id>
BOT_LLM_BASE_URL=http://<host>:<port>/v1
```

in `config/instance.env` (or the answers file) and `./install secret BOT_LLM_API_KEY` (any
value if the endpoint wants none). The endpoint must speak the OpenAI chat-completions API
and support tool calls for the assistant to be useful. The address must be reachable from
the gateway container: not `127.0.0.1`. The install test runs the assistant this way,
against a stub.

## From the setup page or one command

The setup page is <https://jagajaga.me/suslik/setup>. A release's `setup.sh` lets only that page's
origin follow the install (it is built in; a copy of `suslik-setup.html` opened from disk works too).
Someone publishing their own releases sets the repository variable `SETUP_PAGE_ORIGIN` to where they
serve the page.

On a fresh Linux machine the setup page gives you one command that downloads `setup.sh` from
the project's GitHub release, checks it against the SHA-256 the page shows, and only then runs it
as root (a failed download or a wrong checksum stops it with a message). `setup.sh` is pinned to its release: it
carries that release's version and the SHA-256 of the server tarball, downloads only
`suslik-VERSION.tar.gz` from github.com/jagajaga/suslik (and Docker's packages if Docker is
missing), and stops if the checksum does not match. `SHA256SUMS` on the release lists both files
so you can check them yourself (`sha256sum -c SHA256SUMS`).

The command (the setup page fills in the checksum and your code):

```
curl -fsSLo suslik-setup.sh https://github.com/jagajaga/suslik/releases/download/v<version>/setup.sh && echo '<setup.sh SHA-256>  suslik-setup.sh' | sha256sum -c - && sudo sh suslik-setup.sh <SETUP_CODE>
```

The machine needs a public IPv4 address with ports 80 and 443 reachable from the internet: the
setup page and Let's Encrypt connect to it. While it runs, setup opens those two ports for the Suslik
server only; nothing else on the machine is exposed. To stop a setup at any time:
`systemctl stop suslik-setup`. Running the command again replaces a setup that failed.

Once the setup status answers on the server's HTTPS name, `setup.sh` (its background part,
`scripts/setup_boot.py`) tells the setup page the address by itself: one message to
`https://ntfy.sh/<topic>`, where the topic is the first 32 hex characters of the SHA-256 of
`"suslik-relay-topic\n"` and the setup code, holding only `{"v":1,"address":"<address>","mac":"<hex>"}`
(the MAC is HMAC-SHA256 of `"suslik-relay\n"` and the address, keyed with the setup code, so the page
can tell it came from this setup). A few tries with short timeouts; if it never gets through, paste the
address it printed. `--no-report` at the end of the command skips the message.

#### Behind a router or a cloud's NAT

When the machine's own address is private (a home server, an AWS or Google Cloud VM), forward TCP
ports 80 and 443 to it, then add the public address at the end of the same command:

```
... && sudo sh suslik-setup.sh <SETUP_CODE> --public-ip 203.0.113.7
```

The server is then named `<prefix>-203-0-113-7.sslip.io`. With a name of your own that points at the
public address, use `--public-name home.example.com` instead. Without either, `setup.sh` stops before
it changes anything and prints the command to run again, with the address the internet sees this
network at filled in when it can find it. Nothing needs editing by hand. (`SUSLIK_PUBLIC_NAME` in
`/etc/suslik/answers.env` is still read, for a cloud-init or an older setup.)

### A server the setup page creates at Hetzner or DigitalOcean

The page creates the server with a cloud-init that writes your answers to `/etc/suslik/answers.env`
and runs the release's `setup.sh` (checked against its SHA-256) with `SUSLIK_CLOUD_SERVER=1`. On such a
server, and only there, `setup.sh` also:

- turns ssh password logins off (`ssh_pwauth: false` in the cloud-init, and
  `/etc/ssh/sshd_config.d/00-suslik.conf`: `PasswordAuthentication no`, `KbdInteractiveAuthentication no`,
  `PermitRootLogin prohibit-password`), then checks with `sshd -T` that sshd reads them so. Hetzner sets a
  root password for a server made without an ssh key; it no longer opens ssh;
- switches on a firewall (`ufw`): nothing comes in but ssh (22) and HTTPS (80 and 443, the only ports the
  stack publishes).

Until the setup status server has its HTTPS certificate, nothing on the server can tell the page how setup
is going. When something fails before that (downloading `setup.sh` or its check, installing Docker,
fetching Suslik, the hardening above, or getting the certificate), the server switches itself off. The page
asks the provider about the server while it waits, sees that it is off, and says so within about a minute,
with **Try again** (delete this server and create a new one with the same answers) and **Delete server**.
After five minutes without an answer it lists the usual causes. A setup that fails later (the install, the
assistant) is reported by the server itself, with its log.

#### Getting into a cloud server

There is no ssh key on a server the page creates, so the way in is the provider's web console:

- **Hetzner**: Cloud Console ▸ your project ▸ the server ▸ **Rescue** ▸ **Reset root password** (it shows a
  new password once), then **Console** (the `>_` button at the top) and log in as `root` with it.
- **DigitalOcean**: the droplet ▸ **Access** ▸ **Reset root password** (sent by email), then
  **Launch Recovery Console** and log in as `root` with it.

A server that switched itself off must be switched on first (**Power** in either console); its cloud-init
does not run again. The setup log is `/var/log/cloud-init-output.log`, then `journalctl -u suslik-setup`,
and what failed is in `/var/lib/suslik-setup/fail.message`. To use ssh, add your public key to
`/root/.ssh/authorized_keys` from the console: key logins stay on.

### Without the setup page: questions in the terminal

On your own Linux server (Ubuntu 22.04/24.04 or Debian 12, a public IPv4 address or ports 80 and 443
forwarded to it), the same setup runs from one command, with no page and no code:

```
curl -fsSL https://github.com/jagajaga/suslik/releases/latest/download/setup.sh | sudo sh
```

On a checkout of the repository that was never installed, `sudo ./install` asks the same questions
(`./install --manual` keeps the installer's own questions, for an install reachable only from the machine).

It gets Suslik onto the machine, then asks, each with a default that Enter takes:

| Question | What it checks |
|---|---|
| How Suslik thinks: your Claude subscription (you sign in at the end), an Anthropic key or an OpenAI key | a key's shape, then the provider accepts it; a monthly limit in whole dollars (optional) |
| Your name and time zone | the zone is detected; a city works ("Berlin") |
| Your server's address | `https://<name>-<address>.sslip.io` by itself, or a domain of yours (checked in DNS until it points here). Behind a router: the public address, and exactly which ports to forward where |
| ssh password logins | asked only when sshd still takes passwords and an ssh key is installed (root's or yours): yes writes the same keys-only sshd settings as a cloud server gets and checks sshd reads them |
| Backups | an S3-compatible bucket (Hetzner Object Storage, DigitalOcean Spaces or another): Suslik writes, reads and deletes a test file in it before it goes on (`scripts/backup_dest.py`). Or none, with a warning |
| More features (optional) | voice, Gmail and Calendar, flight search, chat imports: each skippable, added later in the apps (Settings ▸ Secrets) |
| Memory import cap | dollars a day or a month for a key, a share of the week for the subscription |
| Automatic updates | on by default: every night at 05:45 in your time zone, after the backup (`scripts/auto_update.py`, the `suslik-auto-update` timer) |

After a summary and your yes, it installs Docker if needed and runs the same setup as the page
(`scripts/setup_boot.py`): the HTTPS certificate, the install, the assistant, the first backup and its
restore test, the Suslik server. It shows each step as it goes; a refused key or a failed step asks you
what to do, in the terminal. With the Claude subscription it prints a sign-in link and asks for the code
Claude shows. Then it checks the installation (`./install doctor`) and shows the end: a QR code to scan
with your phone, the app links, your username, password and authenticator code (once), and the backup
key, which you type three groups of back. Everything else is done from the apps.

Closed the terminal by mistake? Setup goes on (`journalctl -u suslik-setup -f`); run the command again
to follow it, or, once it is done, to see the end again (until an app pairs, 24 hours at most).

Without a terminal (CI), the command takes a complete answers file, `/etc/suslik/answers.env`
(`OWNER_NAME`, `OWNER_TZ`, `AI_PROVIDER` and its key, and any of the others: `SUSLIK_PUBLIC_NAME`,
`BACKUP_S3_ENDPOINT`, `BACKUP_S3_BUCKET`, `BACKUP_S3_ACCESS_KEY`, `BACKUP_S3_SECRET_KEY` or `BACKUP=skip`,
the feature keys, `MEMORY_IMPORT_CAP`, `AUTO_UPDATE=on`), asks nothing and prints the same end.

Automatic updates later: `sudo python3 /opt/suslik/scripts/auto_update.py status` (or `enable`,
`disable`). Each night it fetches the newest published release's `setup.sh` and runs its `update`
(below); a backup still running is waited for; nothing happens when the server is up to date.

### Updating a server made by the setup page

Such a server is the release tarball unpacked at `/opt/suslik` (no git), so `git pull` does not
apply. The newer release's own `setup.sh` updates it, with `update` instead of a setup code:

```
curl -fsSL https://github.com/jagajaga/suslik/releases/download/v<new version>/setup.sh | sudo sh -s -- update
```

It downloads that release's tarball (checked against the checksum it carries), unpacks it beside the
server in `/var/lib/suslik-setup.private/update/`, and hands over to that release's
`scripts/update_release.py`, which runs as the `suslik-update` unit while `setup.sh` shows its output
(a dropped SSH connection does not stop it; `journalctl -u suslik-update -f` follows it again):

1. It compares the files on the server with the release's list of its own files (`MANIFEST.sha256`,
   in every tarball). A release file you changed, or a file of yours where the new release puts one,
   stops the update before anything changes, and it names them.
2. It pulls the new release's images by digest; the running ones stay as they are. A pull that fails
   stops the update, again with nothing changed. The server never builds.
3. It keeps a copy of every release file it will replace or remove in
   `/opt/suslik-data/update-backup/v<old version>/`.
4. It stops the scheduler and the apps' helpers, writes the new release's files in place and removes the
   ones it dropped. Your settings, keys, data and everything else the server made are not touched;
   a setting the new release adds is added with its default.
5. With the new release's code it renders the generated configuration again and recreates every
   container (the assistant is away for a minute or two), then waits up to ten minutes for every
   service to be healthy and prints each one.

If the new release does not come up healthy, the update says so and prints the command that goes back
one step; it never goes back by itself, because the new release may already have changed stored data:

```
sudo python3 /opt/suslik/scripts/update_release.py --rollback
```

That puts the previous release's files back and recreates the containers with its images. Data the
newer release migrated is not changed back (restore a backup for that, [UPDATES.md](UPDATES.md)). An
update that stopped half way (a reboot, a killed session) finishes when you run the same command
again. It never goes to an older release, and it refuses a server whose setup has not finished.

Running the setup command with a code again on a server that is set up does nothing and prints
the update command.

## 3. Day to day

```
./install status                      # services and where the panel is
./install doctor                      # checks with a fix for each failure
./install doctor <module>
./install secret <KEY>                # set or replace a secret; only its readers restart
./install set KEY=VALUE [KEY=VALUE…]  # change settings: checked, instance.env backed up, only readers restart, no builds
scripts/stack ps | logs -f <service> | restart <service>
```

Jobs: `docker exec <project>-scheduler-1 python3 stack/scheduler/scheduler.py --list`
(`--once <job>` runs one now). Logs per job:
`<data>/home/.local/state/suslik/scheduler/logs/<job>.log`. A failing job reaches you
on Telegram through the health monitor.

To change a setting, use `./install set`, not a partial answers file: it accepts only the keys of
`config/instance.example.env` (secrets go through `./install secret`; `MODULES`, `AUTH_MODE` and the
settings that decide which images are built through their own commands), copies
`config/instance.env` to `instance.env.bak-<time>` first, and restarts only the services whose
compose settings take the key or whose code reads it. A re-run of `./install`, with or without an
answers file, writes only the keys it was given and what it derives that changes a value in force:
never a blank for a key it was not given, and `GRAPH_STATE` only when it was given a key or the
provider.

Secrets can also be changed in the web panel (`/secure/secrets/`). The form cannot read
secrets; it stages the new value, and within a minute the scheduler writes it to
`secrets.env`, regenerates the per-service files and recreates only the services whose file
changed.

Updating: `git pull && ./install` (rebuilds what changed). The gateway base image is pinned
in `stack/gateway/Dockerfile` (`OPENCLAW_BASE_IMAGE` overrides it); move the pin on purpose.

**Versions.** Every third-party image is pinned by version and digest in `stack/compose.yml`
and the Dockerfiles, every downloaded binary by checksum, the Python packages by hash
(`scripts/pins.py list`). An install therefore gets the same software today and next year;
an update is a change to those files that arrives with `git pull`.

**Building or pulling.** The stack's own images (the assistant with its browser, the graph
tools, the panels, the scheduler, the sync bridge, the backup tool) are built on your machine
from the checkout: `IMAGE_SOURCE=build`, the default. Once images are published for a
release, `IMAGE_SOURCE=pull` with `IMAGE_NAMESPACE=<owner>/<repository>` (and optionally
`IMAGE_REGISTRY`, `IMAGE_TAG`) makes `./install` pull them instead — no compiler, no
Chromium download from Debian, a few minutes instead of fifteen. `IMAGE_TAG` defaults to the
release tag the checkout is at (or `v<VERSION>` in a release tarball), else `latest`. Both
settings can go into the answers file.
A full release's tarball carries `images.lock`: every one of those images by digest. Setup
(`setup.sh`) then chooses `pull` by itself and pulls exactly those digests, never a tag; an image
whose pull fails is built from the checkout instead, and the setup log says
`images: FALLBACK TO BUILDING <name>: <why>`. A pre-release, or an `IMAGE_SOURCE` in your answers,
builds as described above. Until release day the images are private, so a pull fails and setup builds.
With `pull`, a change you make to the source of one of those images (`graph-tools/`, the
panels) is not built into it; go back to `build` to run your own changes. Keep the checkout
on a release tag, so the scripts it mounts into the containers and the images match.

**Cleaning up images.** The jobs' images (`backup`, `telegram-backup`, `whatsapp-importer`, the
scheduler's, `graphiti-memgraph` for the feeders) are used by `run` only, so between runs no container
holds them and `docker image prune -a` deletes them; the next run then fails or rebuilds. And an image a
container does use loses all but one of its tags to it: the prune removes them one by one, and only the last is
refused. Every image the stack builds or publishes, and every owner module's image, carries the label
`me.jagajaga.suslik.keep`, so a host's own clean-up keeps them with a filter:

```
docker image prune -a -f --filter "label!=me.jagajaga.suslik.keep"
```

A plain `docker image prune -f` (dangling images only) needs no filter: it removes the old builds that a
rebuild left untagged, which carry the label too.

## 4. Modules

```
./install module list
./install module add <name>          # asks for what the module needs, starts it, says what to do next
./install module login <name>        # the interactive sign-in some modules need
./install module remove <name>       # stops it; its data stays
```

`module list` shows a state for each module: **proven** (its jobs ran in the install test on
synthetic data and did their work), **experimental** (a part needs a real account, key or
export and was never run by the test; the line under it says which part and what to do), or
**unavailable**. `./install doctor <module>` reports each of the module's jobs: its last
result in the scheduler, or that it has not run yet.

| Module | Page | One-line summary of the setup |
|---|---|---|
| `auth` | [modules/auth.md](modules/auth.md) | on by default; `./install auth domain <name>` + `./install auth totp` for a domain and a second factor |
| `sync` | [modules/sync.md](modules/sync.md) | add the module, then enter the address and the credentials from `.env` into the LiveSync plugin on each device |
| `media` | [modules/media.md](modules/media.md) | add the module, move `KEY-BACKUP.txt` off the server, `./install doctor media` |
| `gmail`, `calendar` | [modules/google.md](modules/google.md) | create a Google OAuth client (published, redirect `http://localhost:8765/`), then `./install module login calendar --account personal` |
| `telegram` | [modules/telegram.md](modules/telegram.md) | `./install module login telegram` (QR code), media module comes with it. **Experimental**: the sign-in and the export need a real account |
| `whatsapp` | [modules/whatsapp.md](modules/whatsapp.md) | 64-character-key backup, `./install secret WHATSAPP_DECRYPTION_KEY`, `./install module login whatsapp`. **Experimental**: the download needs a real backup |
| `people`, `proactive` | [modules/people.md](modules/people.md), [modules/proactive.md](modules/proactive.md) | nothing to set up; useful once data is imported |
| `tailnet` | [modules/tailnet.md](modules/tailnet.md) | `./install module login tailnet` |
| `backup` | [modules/backup.md](modules/backup.md) | `./install module login backup` (the rclone remote), `BACKUP_REMOTE`, add the module, store the password elsewhere |
| `suslik` | [modules/suslik.md](modules/suslik.md) | add the module, then `./install module login suslik` prints the pairing links for the apps. **Experimental**: no Google push on a self-built server |
| `meetings` | [modules/meetings.md](modules/meetings.md) | the ElevenLabs and Anthropic keys, then add the module: its server is built on this machine. **Experimental**: never run by the install test. A release does not ship its image yet, so the apps do not offer meeting notes on a server made by the setup page |
| Maps Timeline | [modules/timeline.md](modules/timeline.md) | three scripts over a Takeout. **Experimental** |

### Try it with an export first

No live backup needed: a Telegram Desktop export or a WhatsApp "Export chat" file becomes
vault notes with `scripts/import-export.py`. See
[VAULT_FORMAT.md](VAULT_FORMAT.md#trying-the-system-with-an-export).

## 5. Things that can go wrong

| Symptom | Cause and fix |
|---|---|
| `install: this machine is not ready` | the list below it says what; fix and run again |
| `your user id is N` | install as the user with id 1000, or as root |
| the bot does not answer | `./install doctor`; then `scripts/stack logs openclaw-gateway`. A wrong token shows as 401 from Telegram; a wrong owner id shows nothing at all, because strangers are ignored (`./install telegram-id` with the gateway stopped tells you your id) |
| `./install telegram-id` waits forever | the running assistant is consuming the messages: `scripts/stack stop openclaw-gateway` first |
| port 8080 is taken | the installer picks the next free port on the first run; later, set `EDGE_HTTP_PORT` and run `./install` |
| the address range `10.213.7.x` is taken | the installer picks a free `10.213.N` on the first run. Later: set `STACK_NET`, `scripts/stack down`, `./install` (the gateway's trusted proxy address is updated) |
| Memgraph restarts on a small machine, or the health monitor reports `memgraph:memory` | raise `MEMGRAPH_MEMORY_LIMIT_MB` / `MEMGRAPH_MEM_LIMIT` (the whole graph lives in memory), or give the machine more |
| a job fails in `./install doctor` | its log is named there |
| you edited `secrets.env` by hand | `scripts/sync-secrets.sh` |
| you edited `config/instance.env` by hand | `./install` (re-renders the generated config and applies it) |

To remove everything: `scripts/stack down -v` deletes the containers and the graph volume;
then delete the checkout and the data directory.

## 6. What the install test proves

`scripts/e2e-install-test.sh` (about 15 minutes, needs a host that can run a privileged
container) does what this page describes on a machine with nothing on it: a nested Docker
daemon with no images, the public tree built by `scripts/publish-export.sh` and nothing
else from the host, stand-ins for the Telegram Bot API and the model.

**Proven by a pass:**

| Claim | How it is checked |
|---|---|
| The tree a stranger gets installs with one command and no questions | `./install --answers` exits 0 with every service running and healthy; the machine started with no image, container or volume, and the tree has no settings, secrets or state in it |
| Five images build from the tree, including the gateway with a browser | the build is part of the install; the gateway build runs `chromium --version` |
| Nothing is exposed | no port on a public address; exactly one container publishes ports, the auth proxy, on `127.0.0.1` |
| The web panel is behind the generated login | 401 without it, 200 with it, for the control UI, the secrets form and the people panel |
| The assistant holds only its own secrets | the gateway's secret file has no Google, graph database, CouchDB or DeepSeek key name; secret files are mode 600 |
| The graph turns on with an Anthropic key alone | no OpenAI key in the answers; `GRAPH_STATE=on` in `config/instance.env`, the graph server and the embedder running and healthy, the graph server never restarted |
| The assistant reaches its tools and nothing behind them | from inside the gateway container both tool servers answer an MCP `initialize`; a connection to the graph database (Memgraph) or to the socket proxy cannot be opened |
| A message from the owner is answered | the Telegram stand-in delivers "ping" from the owner's id; the gateway calls the model stand-in and sends the stand-in's text back to the owner's chat |
| A stranger is ignored | a message from another id gets no model answer |
| The core jobs work on an empty installation | `vault-snapshot`, `link-people`, `openclaw-watch`, `health-monitor`, `secrets-apply` each run once and succeed; `link-people` reports an empty registry rather than crashing |
| The scheduler is confined | through the proxy it can list containers, and is refused: a container mounting `/`, a privileged one, one mounting the Docker socket, one outside the project, copying files out of a container, removing a volume. No container but the proxy mounts the socket |
| A changed secret restarts only its readers | after `./install secret`, `sync-secrets.sh` run *inside the scheduler* (the web form's path) recreates the gateway and leaves Memgraph, the graph server and the proxy alone |
| The installer is idempotent | a second run exits 0, leaves generated passwords and the gateway config byte-identical, and recreates no container |
| Installing and running changes none of the release's files | the tree's `MANIFEST.sha256` (as `scripts/release-assets.sh` writes it) is taken before the install; after the install, and again at the end of the run, `scripts/update_release.py drift` finds no file that differs, so an update would find no drift |
| `./install doctor` | passes for core and `auth` |
| A module switched on is picked up | after `./install module add`, the running scheduler starts the module's jobs without a restart |
| No false alarm at the first start | nothing about "not running" containers is sent to the owner while the installation comes up |
| `people` works, with and without data | [modules/people.md](modules/people.md): both jobs on an empty installation; then a synthetic roster and contacts give one "same person?" question in the owner's chat, asked once, and People notes in the vault |
| `proactive` works, with and without data | [modules/proactive.md](modules/proactive.md): all jobs on an empty installation send nothing; then a synthetic calendar, meeting and chat give a stored promise and one morning brief in the owner's chat, written with the model stand-in |
| The Maps Timeline scripts run | [modules/timeline.md](modules/timeline.md): a synthetic export in both formats becomes notes, per-day data and tracks |

With `E2E_FULL=1` (about 45 minutes) also: the `media` module and its encrypted round trip; the `sync` module
(the bridge built from the pinned upstream commit with the patch and checksums, a note
written to the vault appearing in CouchDB), then its removal (containers gone, data volume
kept); the Google service starting with no account and the assistant's container reaching
it while holding no Google variable; the switch to domain mode with a test certificate (the
panel redirects to the portal, the portal's login is in its own file), TOTP enrolment from
the command line, and the switch back (the portal container gone, the password prompt back);
and `IMAGE_SOURCE=pull`: the images built during the test are pushed to a registry inside the
test machine, the small ones are deleted, and the installer run again must pull them, build
nothing and end with every service healthy.

And, each from synthetic data, run by the scheduler through the socket proxy:

| Module | Proven | Page |
|---|---|---|
| `backup` | the nightly job with a directory as the target: the graph snapshotted online without a restart, SQLite online copies, an encrypted repository, the restore test finding the live graph counts in the restored snapshot, a second night, a killed run recorded as failed by `backup-recover` | [modules/backup.md](modules/backup.md) |
| `telegram` | from an export in the export tool's format: the note, the photo through its signed link, ciphertext in the store, nothing but notes in the vault. The job without a session fails and says why | [modules/telegram.md](modules/telegram.md) |
| `whatsapp` | from a backup encrypted with a 64-character key given through `./install secret`: decryption, the daily increment merged, media through signed links, the vault. The job without a Google sign-in fails and says why | [modules/whatsapp.md](modules/whatsapp.md) |

**Not proven by it:**

- A real Telegram bot, a real model, a real Google account. The stand-ins accept anything;
  a wrong token or key is not exercised. The model stand-in returns plain text, so **tool
  calls** (vault search, graph memory, browser) are not exercised end to end.
- Graph memory with a real extraction key: the graph server and the embedder start healthy with the
  model stand-in's fake key, and nothing is stored.
- The browser opening a page (only that Chromium is present and starts).
- Let's Encrypt, a browser login with password and code, a real Obsidian client.
- What each module's page lists under "Not checked": above all the sign-in and the export
  from Telegram, the download of a WhatsApp backup from Google Drive, a cloud remote for
  backups, a real model's judgement in the proactive jobs, a real location export.
- Small machines: the sizing rules are unit-tested, not run on a 2 GB machine.
- Other architectures and distributions: the test machine is Alpine with Docker 29 on x86-64.

## 7. Files the installer creates

| Path | What | Back it up? |
|---|---|---|
| `config/instance.env` | who you are, where things live, which modules are on | yes |
| `secrets.env` | every secret you supplied (mode 600) | yes, encrypted |
| `.env` | generated passwords (the graph database, CouchDB, gateway, sync passphrase) | yes, encrypted |
| `state/secrets/<service>.env` | the subset of secrets each service gets; regenerated | no |
| `state/auth/` | proxy config, password hash, portal data | yes |
| `openclaw/openclaw.json` | gateway config, rendered once, then updated key by key | yes |
| `<data>/vault/` | your notes | **yes** |
| `<data>/data/` | job state and logs, media store and keys, importer data | yes |
| `DATA_DIR/memgraph` | the graph (Memgraph's snapshots and write-ahead log); can be rebuilt from the vault, at a cost in API calls | yes (`backup` takes an online snapshot of it) |
