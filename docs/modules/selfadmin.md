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

What the container gets: the checkout (settings and code proposals need it) with
`secrets.env`, `.env` and the per-service secret directory covered by empty read-only mounts;
the state directory; its own secret file holding the bot token only (to message you itself);
Docker through the socket proxy. It publishes nothing.

State: never run on a new install. `tests/test_stack.py` checks the wiring;
`tests/test_selfadmin.py` the service.
