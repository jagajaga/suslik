# Module `selfadmin`: the assistant looks after itself

Adds the `selfadmin` service: it reads the requests the assistant writes under
`openclaw/selfadmin/`, asks you before anything changes, and executes a fixed list of verbs
(status, logs, run a job, restart a service, switch a module or skill, change a setting, ask
for a secret to be replaced, propose and apply code). Design, threat model, verbs, undo and
kill switch: [SELF_ADMIN.md](../SELF_ADMIN.md).

Needs module `auth` (the approval page is part of the secrets panel).

```bash
./install module add selfadmin
scripts/selfadmin enroll     # prints the path of a private file with the address for your authenticator app
scripts/selfadmin on         # until this, every request is answered "switched off"
scripts/selfadmin status
```

Default policy: approval for everything that changes state, a 6-digit code per approval,
upgrades off (`SELFADMIN_UPDATES`). With the login portal (`AUTH_MODE=domain`) you may set
`SELFADMIN_APPROVAL=session` to approve with a click instead of a code.

The worker sees the checkout, its state directory and a read-only mount of the Suslik data
directory so it can check replies against the live chat database. Empty mounts cover
`secrets.env`, `.env` and the per-service secret directory. Docker access goes through the
socket proxy. Its own secret file contains the bot token by default.

## Payment approvals

A Pay tap is checked against the exact summary in the owner's chat. The latest clear
decision wins. A cancellation or a question pauses payment until a fresh approval.
Creating a summary uses one change slot. Checking the answer or redeeming that
single-use summary doesn't consume another slot.

On a hardened stack, set `SELFADMIN_REPLY_PROVIDER=anthropic` or `openai` in
`config/instance.env` to share that provider's key with the worker. The worker uses
the provider to interpret free-text replies and checkout information. Leave it empty
to keep both provider keys out of the worker. A Pay tap needs neither key.

With payment records enabled, `SELFADMIN_QUICK_PAY=on` lets the owner give a one-time
order such as **Pay €12.50 at shop.example.com** in the Suslik app. Use the exact
checkout host. The order expires after five minutes. It must still be the latest message
and match a card checkout below €100. A changed URL, amount or currency stops the
payment. The worker records the order before typing, so it cannot be reused.
Other purchases follow the usual summary and approval flow. Bank authentication still applies.
