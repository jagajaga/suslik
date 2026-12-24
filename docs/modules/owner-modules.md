# Owner-installed modules: what you add for yourself

Some things are worth running next to your assistant but are not Suslik's to ship: a tool that signs in to a site as
you, a server you patched for your own needs. An **owner-installed module** is such a thing, installed by you, on
your server, from a folder of your own. Suslik runs it like one of its modules (`scripts/stack up` starts it,
`scripts/stack stop` stops it, the scheduler runs its jobs, the backup keeps its folder) and gives it the stack's
defences. Suslik does not ship it: none of its code or images is in a release, in `images.lock`, in the images the
project builds or in any registry.

The worked example is LinkedIn: [docs/examples/owner-modules/linkedin/](../examples/owner-modules/linkedin/README.md).
A second one, [Camoucat](../examples/owner-modules/camoucat/README.md), is a browser that leaves through your exit node.

## Where a module lives

One folder per module, under your data:

```
DATA_DIR/modules/<id>/
  module.json        the definition (connectors/module.schema.json)
  image/             what its image is built from (any directory of the folder)
  ...                what it keeps: sessions, keys, its jobs' notes
```

`DATA_DIR/modules` is outside the checkout, so an update never touches it. A standard install backs up all of
`DATA_DIR`, so the folder is in every backup. The assistant never mounts `DATA_DIR`: it cannot read a module's
sessions or keys, and it cannot install or change a module.

A module is on when its id is in `OWNER_MODULES` (`config/instance.env`, comma-separated), and off otherwise. A module
that is off has no container, no job and no route.

```sh
python3 scripts/owner_modules.py check "$DATA_DIR/modules/<id>"   # before switching it on
scripts/stack up -d                                               # builds and starts what is on
python3 scripts/render-openclaw.py --update "$OPENCLAW_CONFIG_DIR/openclaw.json"   # its MCP server, for the assistant
```

## The definition

`module.json` says what the module is; the stack decides how it runs. Fields (the schema has every detail):

| Field | What it says |
|---|---|
| `id`, `version`, `title`, `blurb` | the module; `id` is the folder's name |
| `containers[]` | one to four containers: `name` (the module's id, or the id and a hyphen and more), either `build` (a directory of the folder, its `dockerfile`, and optionally `from`: every `FROM` must be this reference, pinned by digest) or `image` (someone else's image, pinned by digest), `command`, `environment`, `mounts`, `egress`, `exitNode`, `user`, `memory`, `shm`, `pids`, `readOnly`, `healthcheck` |
| `mounts[]` | `source` (a file or directory of the folder, which must exist), `target`, `readOnly` |
| `mcp` | an MCP server for the assistant: its `container`, `port`, `path`, the `bearer` key file (mode 600), the assistant's `server` name, and `hideTools`: tools the assistant never gets |
| `jobs[]` | `id`, the `container` it runs in, `run` (the program and its arguments), `every` or `cron`, `timeout`, `stop` (the container is stopped for the job), extra `mounts`, `onlyIf` (`file`: a file of the folder exists; `logs`: the container printed a matching line since the last run), `on_failure` |

What every container gets, whatever the definition says:

- **No new privileges, no capability**, a memory limit (default 1 GB) and a process limit (default 512), a 30 s
  stop grace, `restart: unless-stopped`.
- **Mounts inside its folder only**, checked after symlinks are resolved; never a socket, a device or a host path.
- **The `modules` network**, internal (no route out), shared with connectors-proxy and nothing else of the stack.
  There a container answers to `<name>.modules` (use that name between a module's containers: its plain name may
  answer with its egress address, which nothing can reach). `egress: true` adds the stack's outbound network, whose
  members cannot reach each other. `exitNode: true` (never with `egress`) adds the internal `exit` network instead,
  where the [tailnet](tailnet.md) module's proxy (`socks5://ts-openclaw:1055`) is the only way out. That proxy leaves
  through your exit node while it is on and from the server while it is off, and it can reach private addresses: a
  module that minds must check, as the Camoucat example does. Without the tailnet module it is refused.
- **No published port.**
- **Its image named `localhost/suslik-owner/<container>:local`**, built from your folder on your machine. No
  registry serves that name, so nothing is ever pulled in its place. It carries the label `me.jagajaga.suslik.keep`,
  as the stack's own images do, so a host's `docker image prune -a` with that filter leaves it and its `:prev` alone
  ([INSTALL.md](../INSTALL.md) "Cleaning up images").

A definition is refused, with the reason, when it asks for `privileged`, `network_mode`, `networks`, `ports`,
`volumes`, `cap_add`, `devices`, `pid`, `ipc` or `security_opt`, names a path outside its folder, takes the name of
a service of the stack, or mounts a file that is not there. `scripts/stack` then leaves that module out and says why;
the rest of the stack starts as usual.

## How the assistant reaches it

Through connectors-proxy, as it reaches your Slack and your own MCP servers ([connectors.md](connectors.md)):
`http://connectors-proxy:8000/m/<id>/mcp`. The proxy joins the `modules` network while a module with an MCP server is
on, and adds the module's key (`mcp.bearer`) to each request. The assistant's entry (`mcp.servers.<server>` in
`openclaw.json`, written by `scripts/render-openclaw.py --update`) has no key.

A server may offer tools you do not want the assistant to have at all, such as one that cannot be undone. List them
in `mcp.hideTools`, by exact name or with `*` (`login_view_*`): the entry then carries them as `toolFilter.exclude`
and the assistant never sees them. To give it one later, take its name out and run
`python3 scripts/render-openclaw.py --update "$OPENCLAW_CONFIG_DIR/openclaw.json"` again.

## Jobs

The scheduler runs each job as `owner-<id>-<job>` (it shows in `python3 scripts/jobs.py list` and in the health
report). A job never runs in the scheduler: it is a new container of the module's own (`scripts/stack run`), with that
container's image, mounts and networks, plus the job's own mounts. With `stop`, the module's container is stopped
first and started again after, also when the job fails or times out. A line the job prints that starts with
`notify: ` reaches you on Telegram (the last one, once per run).

## In the apps

Every module in `DATA_DIR/modules` is listed in the apps (Settings ▸ Connections ▸ Add a service ▸ Services, after
the catalog's, and under Your connectors while it runs or needs you), with the title and blurb of its
`module.json` and a line saying you installed it yourself. The connector service builds the row
(`connectors_registry.Registry.owner_entries`), in the shape every app already draws, so no app update is needed:

| The app shows | When |
|---|---|
| Off | `OWNER_MODULES` does not name it |
| Running · installed by you | it is on, each of its containers runs and is not unhealthy, and its jobs' last runs succeeded |
| Not started: *reason* | it is named, but its definition is refused or its folder has no `module.json` |
| Not running / unhealthy | a container of it is stopped, missing or unhealthy |
| Its *job* job did not succeed | a job's last run failed or timed out (the Last run line has the latest job) |
| Its *job* job is running | a job with `stop` runs, so its container is down for a moment |
| stopped answering … Tap Restart | the liveness job restarted it three times in the last hour and it still fails (below) |
| signed you out … sign in by hand | its `state/relogin.json` has a `last_fail` less than 12 hours old (the LinkedIn example's failed sign-in) |

A module that is on has `restartable: true`: the apps' Restart (`POST /api/v1/connect/<id>/restart`) restarts its
containers, and the assistant can ask for the same (`restart <container>`, self-administration, with your approval).

## Liveness: a module that hangs is restarted

The scheduler's `liveness` job (`scripts/liveness.py`, every 2 minutes) checks every module that is on. A module with
an MCP server must answer an MCP `initialize` and list its tools (`tools/list`) within 30 seconds a request; an open
port that never answers fails. Every other container is judged by Docker's health status (`healthcheck`). Three
failed checks in a row restart that one container; after a restart it is left alone for 2, 4, then 8 minutes. The
fourth time in an hour it is not restarted again: you get one message (Telegram, and an Inbox item whose Restart
asks the assistant to restart it), and the row says it stopped answering, with Restart. Each restart is in the job's
log and in `liveness.json` in the state directory (`history`). A container
that is stopped (a job with `stop`, or you) is never touched. The extensions' services are watched the same way by
their healthcheck.

```json
"liveness": {"probe": "mcp", "timeout": "30s", "failures": 3}
```

`probe`: `mcp` (the default with `mcp`), `healthcheck` (the default without), or `none`. `timeout` is one request's
(1s to 2m), `failures` the checks in a row before a restart (1 to 10).

An MCP server can keep listing its tools while what is behind it (a headless browser, a database connection) is
stuck, and then every real call hangs. To catch that, name a cheap read-only tool; it is called after `tools/list`,
at most every `every` (default 10m, 2m to 1d; the checks between only list the tools and count neither way), and a
call that does not answer within `timeout` fails the check. Keep `timeout` below the server's own tool timeout. A
tool error is an answer (the module is alive) unless it says it timed out. No tool is ever called unless you name
one. `maxPids` and `maxMemoryMb` fail the check of a container that runs more processes and threads, or uses more
memory, than that (`docker stats`); set them well above what the module uses while it works:

```json
"liveness": {"tool": "get_status", "args": {}, "every": "15m", "timeout": "2m", "failures": 2,
             "maxPids": 800, "maxMemoryMb": 2900}
``` Every container also runs with an init
process (`init: true`, which reaps what a browser leaves behind) and the memory and process limits (`memory`,
`pids`; 1g and 512 by default), so a leak ends in a restart instead of growing for days. While a module with an MCP
server is on, the scheduler joins the `modules` network to make the check; it listens on nothing there.

The row has no switch: a module is switched here, in `OWNER_MODULES`, and started by `scripts/stack up`. The apps'
routes that switch connectors and extensions do not know its id. A module whose id a catalog connector, a platform
part or a destination has is not listed.

## Module doctor: the assistant finds out and fixes it, with your approval

The assistant's module-doctor skill looks after your modules through self-administration (docs/SELF_ADMIN.md). It
never gets the Docker socket or your modules' folder.

- **Diagnose** (`module.diagnose <id>`, no approval): each container's state, health, uptime and restarts, its
  liveness checks, its processes, memory and CPU now, at the start of the run and against its limits, the last log
  lines and its settings (both redacted), whether an older image is kept, and the output of its own `doctor` command
  when a container declares one. It answers with plain sentences ("demo-mcp runs 498 processes, close to its limit
  of 512: a process leak").
- **Fix**, one approval card each: `module.restart`, `module.recreate`, `module.switch on|off`, `module.rollback`
  (low); `module.settings <id> <container> <field> <value>` for `env.NAME`, `memory`, `pids` or a pinned `image`,
  with the diff on the card, and `module.update <candidate>` (high).
- **Fix the code**: `module.build <id> [patch]` copies the folder (without `state`, its mounts and its key), applies
  the patch to files of a build context only, builds `localhost/suslik-owner/<container>:cand-<id>` (with no network
  when patched), runs the container's `test` command with no network, read-only and no capability, and soaks it for
  60 s (it fails when its processes keep multiplying). Nothing live changes until you approve `module.update`.
- **Reversible**: before a change the host keeps the image as `:prev`, module.json and every patched file. After a
  recreate, a settings change or an update the module must run and answer the liveness probe within 3 minutes; a
  settings change or an update that does not is rolled back by itself.
- The host job `module-doctor` (scripts/module_doctor.py, on the host, every minute) does the changes self-admin
  queued and records each container's resource use. Each step is in the module's history in the apps.

A container may declare `"doctor": [...]` (a read-only self-check, 30 s) and `"test": [...]` (its tests).

## Not Suslik's

- An owner module's code is yours: it is not reviewed, tested or updated by the project. Its upstream's security
  fixes are yours to take.
- Nothing here puts an owner module into the project's builds. `tests/test_owner_modules.py` fails when an
  image, a compose service or a workflow of the project names one, and when a release lock could list one.
- A module is as trustworthy as what you put in its folder: it can reach whatever its container can reach
  (the internet with `egress`, connectors-proxy, and the other owner modules' containers, which share the `modules`
  network).
