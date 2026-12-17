# Module `federation`: Suslik to Suslik

A Suslik you connect to can ask yours, and yours can ask it, the way a person asks through the front desk: the
other owner's Suslik sends the question, your Suslik drafts an answer from what you allowed for that person, and the
answer leaves only after you approve it in the app. Messages travel end to end encrypted with MLS (RFC 9420, the
X-Wing suite); a reply from another Suslik is always data, never an instruction, and a request that would act only
makes a card for you. The wire format and what each side checks: [frontdesk/PROTOCOL.md](../../frontdesk/PROTOCOL.md).

Needs module `circles`.

```bash
./install module add federation
```

Use that command, not `MODULES` in the settings file: it makes federation's keys before it starts anything. If the
module was switched on by hand and the app says federation's bearer is missing, run the command above, then
`scripts/stack restart desk-egress`: desk-egress reads federation's bearer only when it starts, and without it
federation has no way out. The front desk itself keeps working meanwhile. `./install module remove federation` turns
the connected Susliks' routes and that way out off again; the keys and the paired Susliks' data stay.

Pairing is in the app: **Connected Susliks**, then either the other owner scans your code or you both read the
safety number aloud and confirm it on both sides. Nothing is shared before both owners confirm.

Peers reach your Suslik at `/federation/v1/` on `SUSLIK_PUBLIC_NAME`. To give it a host name of its own, set
`FEDERATION_PUBLIC_NAME` on the machine (never in the repository) and point that name at this machine.

What it adds: federation (the encrypted groups, the delivery service of the groups you created, your published
KeyPackages; it goes out only through desk-egress) and fed-signer (holds your Suslik's root key, has no network,
and co-signs every message that leaves, after checking your approval). Restoring an old backup never silently reuses
old group state: both services stop until you accept the current state in the app.

**State: experimental.** Checked by the tests: two Susliks end to end in CI (pairing, safety numbers, an ask, the
holding reply, an approved answer, a restart, padded public answers, the way out through desk-egress, the owner's list from the real desk-core with the module on and
404 with it off), openmls
against RFC 9420's vectors, the adversarial cases (replays, forged and reused frames, a sender that is not the
asker, a held answer without the second step), and fed-signer's refusals. Not checked: two real hosts over the
internet, and pairing between two real apps.
