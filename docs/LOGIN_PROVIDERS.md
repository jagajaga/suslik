# Adding a password manager

The `logins` module ([modules/logins.md](modules/logins.md)) reads the owner's saved logins
from ONE vault of a password manager. Which manager is a setting (`LOGINS_PROVIDER`); each
is a *provider*: one file in `selfadmin/vaults/` and one line in its `REGISTRY`. Supported
today: Proton Pass (`protonpass`); `fake` is the smallest working example and is used by
tests. Bitwarden / Vaultwarden was removed from the core in 2026-12 (it can come back as an
add-on); `LOGINS_PROVIDER=bitwarden` now fails with an error that says so.

A provider is listed as supported only when it passes the conformance suite
(`tests/test_vault_providers.py`) against a fake of its command-line tool.

## What a provider does, and what it must not

The shared code (`selfadmin/passvault.py`, `selfadmin/logins.py`, `selfadmin/domains.py`)
decides which site an address belongs to (registrable domain; http, IPs, look-alikes and
internationalised names are no site), asks which one when a site has several accounts, asks the owner,
fills, redacts and audits. A provider only answers two questions about one vault: *which
login items are there, with which addresses*, and *what are this one item's values*.

The interface (`selfadmin/vaults/base.py`):

| Member | Returns | Notes |
|---|---|---|
| `name`, `title` | | `name` is the value of `LOGINS_PROVIDER` |
| `capabilities` | `Capabilities` | `supports_totp`, `supports_scoped_tokens`, `supports_vault_restriction` (is the restriction to one vault enforced by the manager's **server**?), `restriction` (one sentence, shown to the owner) |
| `questions`, `setup_steps` | | the settings the installer asks for (`LOGINS_*` keys) and the owner's steps, in order |
| `available()` | `Availability` | the CLI is installed and recent enough; never contacts the vault |
| `status()` | `Status` | signed in? as whom (masked)? which vault? Changes nothing |
| `login(args)` | exit code | interactive, run by the owner in a terminal on the host; prints no secret |
| `logout()` | | ends the session and deletes what the provider stored |
| `install()` | exit code | optional: download the CLI and check its published checksum |
| `list_sites(vault)` | `[Site]` | `{item_id, title, urls, username_masked, has_totp}` for the login items of `vault` only. `urls` as stored: **no domain logic in the provider** |
| `get_credentials(vault, item_id)` | `Credentials` | only for an item of `vault`; anything else is `ItemNotFound`, whatever the id |
| `totp_now(vault, item_id)` | `str` | the current code, `''` without one |
| `owner_commands()` | `{name: fn}` | extra `scripts/logins` commands (Proton's `set-pat`) |

Errors are typed: `NotAvailable`, `NotSignedIn`, `VaultNotFound`, `ItemNotFound`, all
`ProviderError`. Their messages are sentences written in the provider's code plus names from
the settings: never the CLI's output, never a value from the vault. Raise them `from None`,
so no traceback carries what the CLI said.

`Credentials` holds user name, password and the current code. It cannot be printed,
formatted, pickled, copied or JSON-encoded; `fill()` hands the values to the filler and
`clear()` drops them.

## The rules

1. **Host only.** The provider runs in the host's service, never in a container. Its session,
   tokens and the CLI's data live under `<state>/logins/<provider>/`, mode 700
   (`base.private_dir()`), which no container mounts.
2. **Never print a secret.** Not in a message, an error, a log line, the owner's terminal or
   a file other than the session store. `scripts/logins check` shows sites and masked user
   names only.
3. **One vault.** Read one vault, collection or folder, named by `LOGINS_VAULT`. Prefer the
   manager's own server-side restriction (a separate account the vault is shared with, a
   token scoped to one vault) and set `supports_vault_restriction` only when the server
   enforces it. Check membership again in your code for every item you return, including in
   `get_credentials` for an id you did not list.
4. **No secrets in argv.** Other users of the machine can read a process's arguments. Pass
   a password or token in a mode-600 file in the provider's private directory (deleted right
   after) or on standard input; a session key in the environment of that one call. Never put
   a secret into `os.environ` of the service.
5. **A clean child.** Use `base.run()`: a fixed argument list, no shell, an environment built
   from nothing (`base.base_env()` plus your own variables), stdin closed unless you feed it,
   **stderr discarded unread** (CLIs echo anything there), a timeout.
6. **Do not trust the CLI's filters.** Parse its output, keep only live login items of the
   vault, validate ids before putting them into an argument list.

## Writing one

1. Copy `selfadmin/vaults/fake.py` (no CLI) or `protonpass.py` (a CLI with a session) to
   `selfadmin/vaults/<name>.py`; add `"<name>": "<name>:<Class>"` to `REGISTRY` in
   `selfadmin/vaults/__init__.py`.
2. Write a fake of the CLI in `tests/fixtures/fake-<cli>`: a stdlib Python script that
   answers the commands you use from a JSON file of TEST data beside its data directory,
   behaves like the real tool where it matters (signed out / locked states, how filters
   combine, what it prints on stdout, including any session key it prints), appends its
   arguments to `fake-calls.log`, and with `"noisy": true` writes every secret it knows to
   stderr. Compare its output with the real CLI's (`--version`, `status`, help texts) once.
3. Add a harness to `tests/test_vault_providers.py`: a `Harness` subclass that writes the
   shared TEST world (two logins in the allowed vault, one in another vault the account can
   also see) for your fake, knows the item ids and lists the extra secrets (tokens, session
   keys, master password) the suite must never find anywhere. Add it to `HARNESSES`.
4. Run it and the module's tests:

   ```
   .venv/bin/python -m pytest -q tests/test_vault_providers.py tests/test_logins.py tests/test_installer.py
   ```

   A registered provider without a harness fails
   `test_every_registered_provider_has_a_conformance_harness`.
5. Break your provider once on purpose — drop the membership check in `get_credentials`,
   let stderr through, return the raw user name — and watch the suite go red.
6. Document the setup in a section of [modules/logins.md](modules/logins.md): the plan it
   needs, how the host is limited to one vault and who enforces it, where the session lives
   and how long, how to revoke. If the CLI is a separate program the owner installs, add it
   to `OWNER_INSTALLED` in `scripts/third-party-licenses.py` with its licence and run the
   script.

## Candidates

| Manager | CLI | Notes |
|---|---|---|
| 1Password | `op` | **Service accounts** are the best fit of all: a token (`OP_SERVICE_ACCOUNT_TOKEN`, pass it in the environment of each call) that the server limits to chosen vaults, read-only if wanted. `op item list --vault Bot --categories Login --format json`; `op item get <id> --vault Bot --fields username,password --reveal`; `op item get <id> --otp` gives the code. Needs a 1Password Business/Teams plan for service accounts. Proprietary CLI. |
| KeePassXC | `keepassxc-cli` | A local `.kdbx` file: there is no server, so "one vault" is a separate database file that holds only the bot's logins (copy them there; do not point the host at your main database). The database password goes on stdin; a key file in the private directory. `ls -R -f`, `show -s -a UserName -a Password -a URL`, `show --totp`. Codes computed locally. GPL-2.0/3.0. |
| `pass` / gopass | `pass`, `gopass` | GPG-encrypted files in a git repository. One store (or a gopass mount) for the bot, with its own GPG key that only that store is encrypted to: then the host cannot decrypt anything else. URLs and user names are conventions in the file body (`url:`, `login:`); `pass otp` (extension) or `gopass otp` for codes. GPG agent caching needs care (host-only, short TTL). |
| Dashlane | `dcli` | Device registration with the account's master password; no per-vault scope (the device sees the whole account), so the restriction would be this code's only. `dcli password <filter> -o json` returns secrets; check its output format carefully. Business accounts have a separate credentials API. |

None of these is implemented. The interface does not assume a CLI: a provider that talks to a
local server (KeePassXC's browser protocol) or an HTTP API is fine as long as the rules hold.
