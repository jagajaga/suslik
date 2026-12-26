# Camoucat: a second browser that leaves through your exit node

This folder is an example of an **owner-installed module** ([docs/modules/owner-modules.md](../../../modules/owner-modules.md)):
a module you ask for and install on your own server. Suslik does not ship, build or publish it.

It gives the assistant [daijro/camoucat](https://github.com/daijro/camoucat), a Firefox made for agents, beside its
usual browser. Everything Camoucat loads leaves through your Tailscale exit node ([tailnet](../../../modules/tailnet.md)),
with that place's timezone, language and position. The example expects an exit in France. Many sites' terms do not
allow automated access: what you open with it is your decision.

| File | What it is |
|---|---|
| `module.json` | the definition: its container, network, key and MCP route |
| `image/Dockerfile` | the image: Node pinned by digest, the locked npm packages, the browser and its location database |
| `image/server.js` | Camoucat's own MCP server, over HTTP and behind the key |
| `image/exit.js` | the relay every connection of the browser goes through |
| `image/captcha.js` | the `solve_captcha` tool, [CaptchaKraken](https://github.com/CaptchaKraken/CaptchaKraken) on the open tab |
| `token` | you add it: the key connectors-proxy sends to the server (mode 600) |
| `captcha-key` | you add it: your CaptchaKraken key, or an empty file (mode 600) |

## What the relay holds

- **Only the wanted country.** The exit node is one switch for the assistant's usual browser and for Camoucat. While
  it is off, the Tailscale proxy leaves from the server, so the relay refuses every connection and the assistant is
  told to switch the exit node on. The exit is looked up (ip-api.com, through the proxy) at most every 15 seconds
  while a browser is open; when it has moved, open connections are cut.
- **No other way out.** The container is on no network with a route out (`exitNode`, not `egress`).
- **No private address.** The stack, your tailnet and your home network are refused by address and by name. A public
  name that resolves to a private address is not recognised: the name is resolved at the exit.

## Install

You need the `tailnet` module, signed in, with `EXIT_NODE_HOST` set. The image takes about 4 GB. On the server, as the
user that runs Suslik (`PUID` in `config/instance.env`; if it is not 1000, change `user` in `module.json`):

```sh
cd ~/suslik                                       # the checkout
. config/instance_settings.sh
mkdir -p "$DATA_DIR/modules"
cp -r docs/examples/owner-modules/camoucat "$DATA_DIR/modules/camoucat"
( umask 077 && openssl rand -hex 32 > "$DATA_DIR/modules/camoucat/token" )
( umask 077 && touch "$DATA_DIR/modules/camoucat/captcha-key" )
python3 scripts/owner_modules.py check "$DATA_DIR/modules/camoucat"
```

For an exit in another country, change `EXIT_COUNTRY` (two letters) and `EXIT_LOCALE` in `module.json`. Then add
`camoucat` to `OWNER_MODULES` in `config/instance.env`, and:

```sh
scripts/stack up -d                               # builds the image here and starts it; ts-openclaw restarts once
python3 scripts/render-openclaw.py --update "$OPENCLAW_CONFIG_DIR/openclaw.json"
scripts/exit-node on
```

Ask the assistant to open a page "with Camoucat".

## Captchas

`solve_captcha` reads the captcha with a vision model and clicks, drags or types the answer. It needs a model to ask:

- **The hosted API** (the default). Sign in at [captchakraken.com](https://captchakraken.com/signin), then put the key in
  `captcha-key`; no restart is needed. It costs about $0.30 per 1,000 picture answers. Pictures of the captcha and the
  names of the page's site and of the captcha's own host go to CaptchaKraken, through the exit node. With an empty
  `captcha-key` nothing is sent and the tool says it is not set up.
- **Your own server** ([self-hosting](https://github.com/CaptchaKraken/CaptchaKraken/blob/main/docs/self-hosting.md)),
  which wants an NVIDIA card. Set `CAPTCHA_URL` in `module.json`, and `CAPTCHA_LORA_NAME` and `CAPTCHA_LORA_ADAPTER` as
  that page says. Only an address on the `modules` network can be reached. Without a card the 2B model took 17 to 22
  seconds a picture on four server cores: set `CAPTCHA_TIMEOUT_S` to 150 (the default is 45).

It does not solve every captcha.

## Limits

- Every session is a new identity with no cookies: sign-ins are not kept. Three browsers can be open at once, and those
  of a client idle for 30 minutes are closed.
- One browser takes about 1 GB before it opens a heavy page, and a tab can grow with every page it visits on one site
  (85 MB a page on parisattitude.com, not given back until the browser closes). So `memory` is 2 GB for each of the
  three browsers. With 3 GB, three at once stopped the whole server answering, and its liveness check restarted it.
- The browser has no window, so `hand_off` (a person takes over) is hidden from the assistant.
- WebRTC and HTTP/3 have no UDP: the relay carries TCP only.
- A server without a graphics card is recognisable to some sites. Camoucat does not pass every check.
- Its telemetry is off (`CAMOUCAT_TELEMETRY`).

## Updating

Change the versions in `image/package.json` (`camoucore` is the one `camoucat` names), run
`npm install --package-lock-only --ignore-scripts` in `image/`. For `captchakraken`, change `image/requirements.in` to
the same version and run the command it names. Then `scripts/stack build camoucat` and
`scripts/stack up -d`. The build fetches the browser release that version was tested with. `overrides`
in `package.json` gives `camoucore` the same MCP library and `zod` as the server: it pins older ones with known holes.

Open chats keep the old list of tools, and may say Camoucat is offline. While no chat is working, run:

```sh
scripts/stack exec openclaw-gateway node /app/openclaw.mjs mcp reload
```
