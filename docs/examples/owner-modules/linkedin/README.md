# LinkedIn: an example of a module you install for yourself

This folder is an example of an **owner-installed module** ([docs/modules/owner-modules.md](../../../modules/owner-modules.md)):
a module you ask for and install on your own server. Suslik does not ship, build or publish it. No image of it is in
our releases or in `images.lock`, and its code is not reviewed as part of Suslik.

It runs [stickerdaniel/linkedin-mcp-server](https://github.com/stickerdaniel/linkedin-mcp-server) signed in as you,
so the assistant can read your LinkedIn and, when you ask, act there (messages, invitations). Everything it does on
LinkedIn is done as you. LinkedIn's terms do not allow automated access, so you take that risk for your own account.

| File | What it is |
|---|---|
| `module.json` | the definition: its container, mounts, network, MCP route and jobs |
| `image/Dockerfile` | the image: upstream pinned by digest, plus the jobs below |
| `image/jobs/start.sh` | starts the server after clearing Chromium's stale profile lock |
| `image/jobs/relogin.py` | the `check`, `watch` and `login` jobs that keep it signed in |
| `image/jobs/autologin.py` | the tool's own `--login`, with your saved credentials typed in |

What you add yourself, and what stays in the folder and nowhere else:

| Path | What it holds |
|---|---|
| `session/` | the signed-in browser profile (the tool writes it) |
| `token` | the key connectors-proxy sends to the server (mode 600) |
| `secrets/linkedin-cred.json` | optional: your LinkedIn email and password for automatic sign-in (mode 600) |
| `state/` | the jobs' own notes (when it last checked, whether a login is due) |

## Install

On the server, as the user that runs Suslik (`PUID` in `config/instance.env`). `DATA_DIR` is the setting in
`config/instance.env`.

```sh
cd ~/suslik                                       # the checkout
. config/instance_settings.sh
mkdir -p "$DATA_DIR/modules"
cp -r docs/examples/owner-modules/linkedin "$DATA_DIR/modules/linkedin"
cd "$DATA_DIR/modules/linkedin"
mkdir -p session state secrets && chmod 700 session state secrets
( umask 077 && openssl rand -hex 32 > token )
```

Then check the folder before you switch it on:

```sh
python3 ~/suslik/scripts/owner_modules.py check "$DATA_DIR/modules/linkedin"
```

## Sign in

Once, and again whenever LinkedIn asks for a verification code or a captcha. It opens a browser viewer that only
your computer can reach, through an ssh tunnel:

```sh
# on your computer
ssh -L 6080:127.0.0.1:6080 you@your-server
# on the server
cd ~/suslik
scripts/stack stop linkedin-mcp                   # skip on the first sign-in
docker run -it --rm -v "$DATA_DIR/modules/linkedin/session:/home/pwuser/.linkedin-mcp" -p 127.0.0.1:6080:6080 \
  --entrypoint tini localhost/suslik-owner/linkedin-mcp:local -e 143 -- linkedin-mcp-entrypoint \
  python -m linkedin_mcp_server --login --login-viewer
scripts/stack start linkedin-mcp
```

Open the address it prints, sign in to LinkedIn, and let it exit by itself. (`scripts/stack build linkedin-mcp`
makes the image first, if it is not there yet.)

For automatic sign-in later, put your credentials in `secrets/linkedin-cred.json`, mode 600:
`{"email": "you@example.com", "password": "..."}`. Without that file the jobs still notice that LinkedIn signed
Suslik out, and tell you on Telegram.

## Switch it on

Add it to `config/instance.env`:

```sh
OWNER_MODULES=linkedin
```

then:

```sh
scripts/stack up -d                               # builds the image here, starts it and connectors-proxy's route
python3 scripts/render-openclaw.py --update "$OPENCLAW_CONFIG_DIR/openclaw.json"
```

The assistant gets one MCP server, `linkedin`, at `http://connectors-proxy:8000/m/linkedin/mcp`, with no key in its
settings: connectors-proxy adds `token` to each request. `scripts/stack stop` stops it with everything else; to
switch it off, take it out of `OWNER_MODULES` and run `scripts/stack up -d --remove-orphans`.

## Tools the assistant does not get

Off by default, in `module.json`:

- **`submit_easy_apply`** sends a job application as you; it cannot be taken back. **`save_job`** saves a job to
  your list. Both are in `mcp.hideTools`, so the assistant never sees them.
- **`open_login`** and **`login_view_*`** show LinkedIn's sign-in inside a chat app that can draw it (an MCP App
  over stdio). Over this module's HTTP connection they only refuse; signing in is the jobs' and "Sign in" above.
  Also in `mcp.hideTools`.
- **`LINKEDIN_MCP_REMOTE_TOOLS=off`**: from 4.32 the server fetches extra tools from its author's catalog when it
  starts (today a link to a sponsored social-media service) and sends their calls there. Off, it fetches nothing.

To give the assistant one of the hidden tools, take its name out of `mcp.hideTools` and run
`python3 scripts/render-openclaw.py --update "$OPENCLAW_CONFIG_DIR/openclaw.json"` again. To let the server fetch
its catalog, delete `LINKEDIN_MCP_REMOTE_TOOLS` and run `scripts/stack up -d`.

## Asking the assistant to install it

The assistant cannot install a module by itself: it does not see `DATA_DIR`, cannot build images and cannot change
`config/instance.env`. It can walk you through the steps above, and explain what the definition asks for.

## Your own changes

Fixes to upstream's files go in `image/` as more `COPY` layers. When you move to a new upstream version, change the
digest in both `image/Dockerfile` and `module.json` (`build.from`); a Dockerfile whose `FROM` differs from
`build.from` is refused.
