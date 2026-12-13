# The setup page's gate

The gate is the only code on the setup page that can send data: a state machine written in
Lean 4 (`Gate/`), compiled to WebAssembly. Its properties are Lean theorems, checked whenever
the gate is built.

## Theorems

`scripts/check-axioms.sh` checks every theorem listed here (one per line: a dash, the name in
backticks, a colon, what it means) and fails if this list and its own differ, or if any of
them rests on an axiom other than `propext`, `Classical.choice` and `Quot.sound`.

- `step_dest_allowed`: every request `step` emits goes to the chosen provider's API (for Hetzner, either of its two: `api.hetzner.cloud`, and `api.hetzner.com` for a Storage Box), to the new server's known address, to a key service's API for a key check (`api.anthropic.com`, `api.openai.com`, `api.elevenlabs.io`, `api.deepseek.com`, `api.fireflies.ai`), or, in Linux mode while no server is set, to the relay (`ntfy.sh`).
- `step_paths_ok`: every request path `step` writes starts with `/` and uses only `[A-Za-z0-9/._?=&-]`.
- `gate_dest_in_csp`: every destination's host is allowed by the page's `connect-src`.
- `parse_render`: the `connect-src` text the build writes parses back to the gate's source list.
- `csp_iff_allowlist`: `connect-src` allows an `https` host exactly when the gate's allowlist does.
- `csp_https_only`: `connect-src` allows no scheme but `https`.
- `url_host`: a request's URL has its destination's host, as the browser's URL parser reads it.
- `step_secrets_placed`: each secret goes only in requests to where it belongs (the cloud token to the provider's API, Hetzner's Storage Box API included, the fetch token to the provider, the setup code to the provider or the server, the sign-in code to the server, the AI keys to the provider or to the server (a Linux server's answers, or a cloud server's asked for again after it refused a key) and each to its own service's check (the Anthropic key to `api.anthropic.com`, the OpenAI key to `api.openai.com`), each "More features" key (`FeatureKey`) only to the server, never to a provider, the ElevenLabs, DeepSeek and Fireflies keys besides to their own service's check (`FeatureKey.checkedAt`), and the Storage Box password (`boxPassword`) only to Hetzner's Storage Box API, never to the server). No secret may go to the relay.
- `render_noninterference`: a secret a request does not list cannot change a single byte of it.
- `relay_no_secret`: a request to the relay lists no secret, so (`render_noninterference`) no secret can change a byte of it.
- `answers_roundtrip`: the answers file's text reads back, through the model of the installer's reader, as exactly the keys and values written (keys `[A-Z][A-Z0-9_]*`, values `valueOk` accepts).
- `server_from_provider_or_user`: the server changes only to what the provider's answer to a pending create, get or find describes (`Provider.parseFor`), or in Linux mode on the user's typed address.
- `server_shown_before_request`: a request goes to the server only once the page has reported (`serverShown`) that it shows the address, and does not change the server. That the address really is on screen when the page says so is page code's part (see "What is trusted").
- `server_change_hides`: every change of the server hides its address again, so the page must show the new one (`serverShown ip`, accepted only for the current server's address) before anything is sent to it.
- `mode_fixed`: once chosen, the mode (cloud at one provider, or Linux) never changes.
- `at_most_one_create`: while a create of the server, a Storage Box or a Spaces key is issued, `step` sends no request that creates another of it (`Request.creates`, read from the request's method, host and path).
- `create_sets_flag`: a request that creates one marks its create issued.
- `post_is_create`: every `POST` `step` sends to a provider's API (`Dest.isProvider`) is one of those creates, so `at_most_one_create` covers every one. (The Fireflies key check is a `POST` too, a GraphQL read, to Fireflies' API, not a provider's.)
- `backup_targets_own`: a request that reads or deletes a Storage Box (`/v1/storage_boxes/<id>`) names the box the gate made (`boxId`), and one that deletes a Spaces key (`/v2/spaces/keys/<key>`) the key it made (`spacesKeyId`).
- `ssh_key_json_safe`: every byte of a server ssh key the gate accepts (`sshKeyOk`, an OpenSSH ed25519 line) is printable ASCII and neither `"` nor `\`, so the key cannot end the JSON string of the box create it is written into, nor add a line.
- `backup_ids_from_provider`: those ids change only to what the provider's answer to the gate's own pending create (or, for a box, its lookup by the create's name) describes.
- `stepBytes_requests`: every request in the byte output of `stepBytes` (the WebAssembly module's `gate_step`) is a request `step` returned for the decoded event, its secrets filled in by `render`, so the theorems above hold of the bytes.
- `cloud_init_note_local`: for Other provider, `renderCloudInit` sends no request and changes nothing; its cloud-init note, secrets filled in, goes back only to the page, and neither the cloud token nor the sign-in code can change a byte of it (see below).
- `output_roundtrip`: `decodeOutput` reads back exactly the items `encodeOutput` wrote (when every length fits its `u32`).

A server destination is `<prefix>-<dashed-ip>.sslip.io` or its nip.io twin (`Dest.server`): the
install's name prefix, from the `SUSLIK_NAME_PREFIX` answer (Cloud, and the cloud-init for another
provider) or the typed address (Linux), keeps its certificate name its own on a reused address.
The wildcard services resolve such a name to the address in it whatever the prefix, so
`step_dest_allowed` constrains the address; every destination's host, any prefix included, is
well formed (`url_host`) and allowed by `connect-src` (`gate_dest_in_csp`).

## The WebAssembly module

`wasm/build.sh` builds `.lake/build/gate.wasm` and writes `.lake/build/connect-src.txt` (the
output of `lake exe gate-csp`). The module is the C Lean emits for `Gate.Wire` and the modules
it imports (not `Gate.Proofs`, which nothing imports at run time), compiled with wasi-sdk
(pinned by sha256 in `wasm/TOOLCHAIN`) and linked with `wasm/leanrt_min.c`, the few `lean.h`
runtime functions the gate uses, and `wasm/glue.c`, its exports. It has no imports. A Lean
symbol the gate does not define fails the build by name (`scripts/check-c-symbols.sh`); a
missing runtime symbol fails the link.

An event is at most 8 MiB (`gate_alloc` traps above that). Any trap poisons the instance:
every export traps from then on, so a step cut short is never resumed on half-freed state; the
host must start a new instance.

The byte format is in `Gate/Wire.lean`; `setup/src/wire.js` is the page's side of it.
`lake exe gate-vectors` writes `setup/test/wire-vectors.json`, the native gate's output for
the scripted event lists, and `node --test setup/test/wasm.test.mjs` requires the module and `wire.js`
to agree with it byte for byte.

## Where secrets leave the gate

A secret value leaves the gate in exactly two ways. This is by construction rather than a theorem
of its own: of the items the gate outputs, `render` fills secrets into requests, and `noteItem`
(`Gate/Wire.lean`) reads the secrets only for the `cloudInit` note; every other note is built
from the state and the answers to requests alone.

- **In a request**, filled in by `render` as the request leaves, and only to where it belongs
  (`step_secrets_placed`). The setup code may go to the provider (in the user data) and to the
  server (`X-Setup-Code`), and `SecretKind.AllowedTo` allows it there only: never to a key
  service or the relay.
- **In the cloud-init for Other provider.** In Linux mode, `renderCloudInit` makes the gate
  return a `cloudInit` note: the cloud-init a create would send as user data (the AI keys, the
  setup code and, for a pre-release, the fetch token), for the user to paste into another
  provider's create-server form. It is refused under the same conditions as a create, less the
  cloud token. Page code does not assemble it: the gate returns the text to the page that typed
  those secrets and to nothing else, and makes no request; the cloud token and the sign-in code
  are not in it (`cloud_init_note_local`, with `cloudConfig_secrets`), and neither is any "More
  features" key (`cloudConfig_no_feature`).
- **The Storage Box password** (`SecretKind.boxPassword`), which the page makes up for a Hetzner
  Storage Box, goes in one request only, the box create (`POST /v1/storage_boxes` to
  `api.hetzner.com`, `Gate.Backup`), and nowhere else: not to the server, not in an answers file or
  a cloud-init, not in a note (`step_secrets_placed`, `cloudConfig_no_box`). The server reaches
  the box with its own ssh key, whose public half (`setBoxSshKey`, `sshKeyOk`; not a secret) is
  also only in that create. The box's user and host, and for DigitalOcean the Spaces key the gate
  makes, come back to the page in the provider's answer (`storageBox`, `spacesKey` notes, like the
  catalog's); those are the provider's values, not the gate's secrets, and the page gives them to
  the server as "More features" keys.
- **The "More features" keys** (`SecretKind.feature`, the optional keys of `setup/src/keys.js`) go
  in one request of their own, `POST /setup/keys` to the shown server (`sendKeys`, `keysFile`),
  sent when the server asks for them, and again when it asks a second time late in the install
  (`sendKeysLate`); they are never in an answers file or a cloud-init, so the provider never sees
  one (`step_secrets_placed`). The answers carry only `SETUP_KEYS=yes`, which the gate requires
  whenever a feature key is given and allows with none yet (keys may be typed during the
  install). The keys file holds every feature key given by the time it is sent, so one set after
  the create (a Storage Box's host and user) is in it; with none given it is empty.
- **In a key check** (`checkKey`, `Gate.Check`): before a create, in any mode, the page may check a
  key the user typed at its own service: the Anthropic and OpenAI keys, and the ElevenLabs,
  DeepSeek and Fireflies "More features" keys, each in a request to that service's API alone
  (`step_secrets_placed`), one pending per service. Only the HTTP status comes back to the page
  (`keyChecked`), never the body.
- **Never to the relay.** In Linux mode, while no server is set, the page may poll the ntfy.sh topic
  it made up, to which the Linux command reports the machine's address (`pollRelay`,
  `GET /<topic>/json?poll=1`, one pending at a time). The request lists no secret
  (`relay_no_secret`). The answer goes back to the page as it came, at most 16 KiB (`relay`);
  the page checks the message's HMAC and then types the address in (`setLinuxServer`) like the
  user would. The gate takes nothing from the relay.

## The host

`setup/src/gate-host.js` runs the module in the page and is the only page code that calls
`fetch`. It sends each request exactly as the gate rendered it: URL, headers and body untouched,
no credentials, no referrer, no cache, redirects treated as errors, 15 s timeout. It gives the
gate a `response` or `netError` for each request, and page code cannot send either. On the real
network it runs only the module embedded in the page.

The bundler runs every module in its own scope. The host runs before every other module except
`wire.js`, its own import. At that point it captures what it needs and then locks the page down:

- The network APIs become functions that throw, non-configurable and non-writable: `fetch`,
  `fetchLater`, `XMLHttpRequest`, `WebSocket`, `WebSocketStream`, `WebTransport`, `EventSource`,
  `RTCPeerConnection`, `webkitRTCPeerConnection`, `Worker`, `SharedWorker`, `window.open`,
  `navigator.sendBeacon`, service worker `register`, and `Cache` `add`/`addAll`.
- The built-ins that the host and `wire.js` work with are frozen, and their global names are
  fixed.
- If any part of this fails, `createGate` refuses to run (`gateFailed`, reason `lockdown`).

What this defends against, and what it does not:

- **What the proofs cover.** They are about the gate: what it sends, and where.
- **Mistakes and ordinary page code.** The host's lockdown, the page's `connect-src` (enforced by
  the browser) and the network lint (`setup/check-network.mjs`) guard against these: a stray
  request, a library that phones home, a module that touches what it should not.
- **Out of scope: a deliberately hostile script inside the page itself.** Such a script would
  have to be our own reviewed code.
- **Navigation through `location` cannot be removed.**

## What is trusted

The theorems hold of the Lean model and of the bytes `stepBytes` returns. They do not cover:

- the browser: its CSP (`connect-src`) and its WebAssembly enforcement. `connect-src` limits the
  page to the provider APIs (Hetzner's two and DigitalOcean's), the key services' APIs (Anthropic,
  OpenAI, ElevenLabs, DeepSeek, Fireflies), the relay (`ntfy.sh`) and any name under `*.sslip.io`
  and `*.nip.io`; which key goes to which of those is the gate's decision, not the browser's;
- Lean's compiler, which turns the proved functions into C;
- wasi-sdk's clang and wasm-ld (pinned by sha256 in `wasm/TOOLCHAIN`), which turn that C into
  `gate.wasm`;
- `wasm/leanrt_min.c`, the few `lean.h` runtime functions the module uses;
- `wasm/glue.c`, the module's exports, which hand-manage the event buffer and the output;
- `src/gate-host.js`, the page code that feeds events to the module and sends the requests it
  returns;
- `src/wire.js`, which decodes the URL, headers and body of each request the host sends
  (checked against the native gate's output by `setup/test/wasm.test.mjs`);
- the bundler (`setup/build.mjs`), whose per-module scopes the host's lockdown relies on;
- page code reporting what it shows: `serverShown` (property 3's "the page has shown the
  address") and the address the user typed (`setLinuxServer`) come from the page, and the e2e
  tests (`setup/e2e`), not the proofs, check that the address is on screen when it is reported;
- page code checking the relay's message: the HMAC over the address a Linux machine reports is
  checked by the page before it sends `setLinuxServer`, not by the gate.

## Re-check it yourself

Needs Linux on x86_64 (`wasm/build.sh` fetches wasi-sdk's x86_64-linux build, and the commands
below use `sha256sum`), [elan](https://github.com/leanprover/elan) (the toolchain in
`lean-toolchain` is fetched by it), `python3` and `curl`. From a checkout of the commit the page
names:

```
cd setup/gate && lake build && scripts/check-axioms.sh && scripts/check-subset.sh && wasm/build.sh && lake exe gate-csp
```

`lake build` re-checks every theorem; `check-axioms.sh` fails when a theorem rests on an axiom
beyond the three above or this list and the code differ; `check-subset.sh` fails when the
run-time Lean leaves its subset; `wasm/build.sh` writes `.lake/build/gate.wasm` and
`.lake/build/connect-src.txt`; `lake exe gate-csp` prints the `connect-src` text.

### Compare with a downloaded `suslik-setup.html`

The page shows the commit it was built from. Check out that commit, run the command above, then:

```
node setup/build.mjs --commit <that commit> --out /tmp/rebuilt.html     # from the repository root
```

For a release page, pass the same `--release`, `--setup-sha256` and `--setup-url` the release was
built with, and compare `sha256sum` of the two files. To compare the parts: the page's
`<meta http-equiv="Content-Security-Policy">` must contain exactly the `connect-src` text
`lake exe gate-csp` prints, and the base64 text in `<script id="gate-wasm">`, decoded, must be
byte-identical to `.lake/build/gate.wasm`.

CI runs the same steps on every change under `setup/` (`.github/workflows/setup.yml`).
