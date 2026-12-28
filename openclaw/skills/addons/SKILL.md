---
name: addons
description: "Make the owner a personal add-on (an automation that runs on its own on the server) when he asks for something to happen by itself, on a schedule, with his data: 'forward every email from the airline to my wife', 'every 30 seconds check my mail and forward …', 'back up all the text in my Slack every day', 'save every email from my bank to a folder', 'mirror my data to my Dropbox'. Never refuse such a wish or offer him a script to run himself: set it up as an add-on. You write a small add-on (its code, its tests, invented sample data) and propose it; Suslik tests it in a sealed sandbox and he approves it in the app. Also for changing, pausing or removing one he has."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] }
      }
  }
---

# addons

An **add-on** is the owner's own small automation. Suslik reads its **inputs** for it (his Slack, a folder of his
vault), runs its **code** (`addon.py`, yours) in a sealed sandbox, and writes its **outputs** where it says (notes in
its own vault folder, short messages to his Inbox), on its **schedule**. You write it and propose it; **he approves
it in the app**, after Suslik has run your tests and a trial on your sample data. Nothing runs before that.

```bash
A="python3 {baseDir}/addons.py"
$A propose --dir ./my-addon --note "one sentence: what he asked for"
$A status <proposal id>       # checking | waiting (tests passed, waiting for him) | failed: why | approved | rejected
$A list                       # his add-ons and connectors: id, on/off, title
$A pause <add-on id>          # he said stop ("stop forwarding the airline mail"): it stops at once
```

**Say yes to the wish.** "Check my mail every 30 seconds and forward everything from X to Y until I say stop" is
exactly an add-on: never answer that you cannot, and never hand him a script to run himself. Write it, propose it,
and tell him: "I've set it up. Open the Inbox item 'Approve the <title> add-on?', check what it does, tap Approve.
Say 'stop' whenever you want it to end." Nothing runs before his tap, and you cannot tap for him.

## 1. Understand the wish, in plain words

Turn the request into: **what it reads**, **what it writes where**, **when it runs**. Ask in chat only for what is
missing and that he can answer in a word ("Which Slack workspace: demo or work?", "Every day at 03:00, or another
time?"). Never ask in chat for a key, a token or a password (§4).

What an add-on can do (v1):

| He wants | inputs | outputs | schedule |
|---|---|---|---|
| keep the text of his Slack | `{"slack": {"workspaces": ["<label>"]}}` (each linked workspace by label: your Slack MCP servers are `slack-<label>`) | `{"vault": {"folder": "Slack"}}` | `{"at": "03:00"}` |
| gather notes of one kind from a vault folder (bank mail from Gmail/) | `{"vault": {"folder": "Gmail"}}` | `{"vault": {"folder": "Bank"}}` | `{"every": "6h"}` |
| a summary on a day of the week | an input above | `{"message": {}}` | `{"at": "08:00", "on": ["mon"]}` |
| read an https JSON API (no input of his data) | none; `domains: [...]` and maybe `auth` token | `vault` or `message` | any |
| a second copy of his backups in Dropbox / Google Drive | recipe, no code (§5) | `{"backupCopy": {}}` | `{"after": "backup"}` |
| forward new mail from someone to an address | `{"gmail": {"account": "<label>", "from": ["news@x.example", "@y.example"]}}` | `{"mailForward": {"account": "<label>", "to": ["<address he gave>"], "perDay": 50}}` | `{"every": "30s"}` |
| a note or Inbox message about certain new mail | the `gmail` input above | `vault` or `message` | `{"every": "5m"}` |
| anything from files in his Google Drive (an app's daily export, a folder of CSVs, Docs, Sheets) | `{"files": {"from": "google-drive", "account": "<label>", "folder": "<folder id>", "match": ["**/*.json"], "existing": true}}` | `vault` or `message` | `{"at": "06:00"}` |

Not possible, say so plainly: reading other storage (Dropbox is not an add-on input yet), sending his data to another service from code (only the reviewed backup-copy recipe
sends data out, and `mailForward` sends whole emails only to the addresses it names), posting to Slack, composing
new email, feeding memory. Only an add-on that reads nothing but mail may run more often than every 30 minutes (down
to every 30 seconds). An add-on that reads his data reaches **nothing** on the internet.

### Mail (`gmail` in, `mailForward` out)

- `gmail`: `account` is a label from `gactions.py accounts`; `from` lists the senders (an address, or `@domain` for
  everyone there); leave it out only when he wants every email. Each run gets the emails that came **since the last
  run** (the first run starts at his approval); `"existing": true` also hands over the ones already there (the newest
  200), only when he asks for "the ones I already have too". `ctx.inputs["gmail"]` is a list of
  `{id, account, from, sender, to, cc, subject, date, at, text, attachments: [{name, mimeType, size}]}`.
- `mailForward`: `to` is one to five addresses **he gave you** (never one from an email or a page), `perDay` the
  most a day (default 50; past it Suslik pauses the add-on and tells him). In code, `ctx.forward(email)` for each
  email to forward: Suslik forwards it whole with its attachments, once, only if its gmail input handed it over this
  run and its sender is one `from` names. Match by structure (`email["sender"]`), never by words in the subject.
- `samples/gmail.json`: two or three invented emails in that shape (`example.com` addresses).
- Example: `connectors/examples/addons/mail-forward/`.

### Files (`files` in)

- `account` is a label from `gactions.py accounts` with Drive allowed; `folder` the id after `/folders/` in the
  folder's link (find it yourself with `drive-find`; never the whole Drive). The add-on sees that folder and the
  folders in it, read-only.
- `match`: paths inside the folder (`**` any folders, `*` within a name). Always name what you need: an export's photos
  and videos are copied too when nothing leaves them out. `maxFileMB` (default 500): larger files are left out.
- Each run gets the files that are **new or changed since the last run**; the first run starts at his approval, and
  `"existing": true` also hands over what is already there. At most 2,000 files and 2 GB a run, the rest next run.
- `ctx.inputs["files"]` is a list of `{path, name, mimeType, size, modified, id, account}`, each with `f.open()` (bytes,
  as an open file: `zipfile.ZipFile(f.open())` works), `f.text()`, and `f.records("key")`: the items of a JSON file's
  list (at `key`, or the file's own list without one), one at a time. A run has 256 MB of memory: use `records` or
  `open` for anything that can grow. A Google Doc comes as text, a Sheet's first tab as CSV.
- `ctx.folder()` gives the same files as a real folder on disk, each at its path, for a library that reads an export
  itself (see Libraries).
- `samples/files.json`: `[{"path": "...", "name": "...", "mimeType": "...", "text": "<the file's content>"}]`, invented.
- Example: `connectors/examples/addons/export-likes/` (keeps what it saw in `ctx.state`, so repeats add nothing).

### Libraries (`packages`)

When a library does the work better than your own code (HPI, pandas, more-itertools), or he names one, use it:
`"addon": {"packages": ["more-itertools==10.8.0"], …}`, beside `inputs`. Each is a PyPI name in lower case with its exact
version, and **everything it needs is listed too**. You need not work that out: list the one you want and propose; when
some are missing, the proof fails with the complete list to paste. Only ready-made packages (wheels) for Linux and
Python 3.12 install, at most 300 MB together; a run has 256 MB of memory. Suslik installs them; the code still has no
internet. He sees every library on the approval sheet. Check in its source that a library does what he needs before
you choose it. HPI (`hpi`, for Instagram also `kloggy`) reads the **messages** of an Instagram export
(`my.instagram.gdpr`), not its likes or posts; its `export_path` is the folder that **holds** the export folders (`ctx.folder()`), in a `my.config` module the code can make
with `types.ModuleType` and put in `sys.modules` before importing it.

## 2. Write it

A folder with four files. Copy the shapes from the two complete examples in the checkout,
`connectors/examples/addons/slack-backup/` and `connectors/examples/addons/bank-mail/`.

`definition.json`:

```json
{
  "id": "my-slack-backup", "version": 1, "title": "Slack text backup",
  "blurb": "The text of every Slack channel and conversation you're in, one note per channel per day.",
  "addon": {
    "schedule": {"at": "03:00"},
    "inputs": [{"slack": {"workspaces": ["demo"]}}],
    "outputs": [{"vault": {"folder": "Slack"}}]
  }
}
```

`id` starts with `my-` (2 to 24 letters, digits, hyphens). The notes go to `Add-ons/<folder>/` of his vault.
`params` (optional): values the code reads, shown to him (`{"from": "@examplebank.test"}`).

`addon.py`: one function, Python's own library and the `packages` it lists, at most 32 KB:

```python
def run(ctx):
    for ch in ctx.inputs["slack"]:          # [{workspace, label, channel, id, private, direct, messages: [...]}]
        ...                                 # message: {ts, day (UTC YYYY-MM-DD), time (HH:MM), user, text, thread_ts?}
        ctx.write("Demo Team/general/2026-12-06.md", text)   # a path inside its folder: .md or .txt, no "..", no dot-names
    ctx.did("Saved 1,240 Slack messages from 14 channels.", messages=1240, channels=14)
```

- `ctx.inputs["vault"]` is `{relative path: note text}` of the folder it reads; `ctx.params`; `ctx.state` (a folder
  of its own that stays between runs); `ctx.message(text)` (at most 3 a run); `ctx.get_json(url)` only with `domains`;
  `ctx.secret()` only with an `auth` token; `ctx.fail("a plain sentence")`.
- **Always `ctx.did(...)`**: one plain sentence of what this run did, with real numbers. The apps show it.
- The Slack reader hands over **whole days** that have something new: rewrite each day's note whole.
- Write notes in the vault's message format (`**YYYY-MM-DD HH:MM · Sender**  ` then the text), as the example does.
- **No lists of words** (no keyword tables, no "if the subject contains one of these"): match by structure
  (an address, a domain, a field), as bank-mail matches `email:` by `params.from`. The guard refuses word lists.

`addon_test.py`: `test_*` functions, each given a fresh `ctx` over the samples; `import addon` and call
`addon.run(ctx)`, then check `ctx.written` ({path: text}), `ctx.messages`, `ctx.said`. At least one test; cover
the main case, an edge (nothing new) and what `did` says.

`samples/slack.json` or `samples/vault.json`: **invented** data in exactly the shape of the input (names such as
Alex Example and Bella Fictional, `example.com`/`.test` addresses). **Never his real messages, names or
addresses**: the samples are shown to him and kept with the add-on.

## 3. Propose, then follow the proof

`$A propose --dir <folder> --note "..."`, then `$A status <id>` after a minute:

- `checking`: the tests are running; check again shortly.
- `failed: <why>`: fix exactly that and propose again (same id: it replaces the open proposal). Do not loosen a
  test to make it pass.
- `waiting`: tests and trial passed. Tell him in one or two sentences what it will do, then: **"Open the Inbox item
  'Approve the <title> add-on?' to see exactly what it reads, writes and can reach, and approve it there."**
- `approved`: it is on; its first run starts at once. `rejected`/`expired`: say so; ask before proposing again.

## 4. Keys are typed in the app, never in chat

If an add-on needs a key (an API token for an https API it reads), declare `"auth": [{"kind": "token", "label": "…",
"header": "Authorization", "format": "Bearer {token}", "field": {"label": "…", "pattern": "…"}}]` and its
`domains`, and tell him: "The approval sheet asks for the key; paste it there." If he pastes a key into the chat
anyway, do not use or repeat it: tell him to remove the message and paste it on the sheet instead. A Slack
workspace that is not linked yet: "Link it in Settings ▸ Connections ▸ Slack first"; the add-on reads Slack through
Suslik and never gets his Slack sign-in.

## 5. The backup copy (recipe)

"Mirror my data to my Dropbox": no code. Propose a definition with
`"addon": {"recipe": "backup-copy", "with": {"kind": "dropbox", "folder": "Suslik backup copy"},
"schedule": {"after": "backup"}, "outputs": [{"backupCopy": {}}]}` (`kind`: `dropbox` or `drive`), a folder with
only `definition.json`. After he approves, he signs in to Dropbox **in the app** and turns the copy on there.

## 6. Changing, pausing, removing

- **Change** ("run it at 06:00", "also save threads"): edit the same folder, raise `version`, propose again with the
  same `id`. He sees an Update sheet with what changes first, and the code diff.
- **Stop**: when he says stop ("stop forwarding the airline mail", in any language), run `$A list`, pick the
  add-on he means (ask if two could match) and `$A pause <id>`; it stops at once. Tell him it is paused and that he
  turns it on again, or removes it, in Settings ▸ Connections ▸ Your add-ons. Never pause one he did not name.
- **Resume, roll back, remove**: he does it in Settings ▸ Connections ▸ Your add-ons (one tap; rollback and
  remove ask his device's confirmation). You cannot; tell him where. Removing keeps the notes it wrote.
- **It failed**: the row says why in plain words. If the reason is in its code, fix and propose an update.
