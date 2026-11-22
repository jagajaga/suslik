---
name: meeting-voices
description: "Name and unite voices from recorded meetings: replies to a '🗣 Who is this?' voice message (ref: voice-NNNN), 'voice #7 is Sasha', 'voice #12 is the same as #7', or who the meeting voices are."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["curl", "python3"] }
      }
  }
---

# meeting-voices

Meeting Sync transcribes the user's recorded meetings and remembers
every voice. Unknown recurring voices are anonymous ("voice #7"). From time to time the server
sends the user a **voice message** with a few clips of one such voice, captioned
`🗣 Who is this? — voice #7, heard in 3 meetings … ref: voice-0007`.

## When the user replies to a "Who is this?" message

The quoted message contains `ref: voice-NNNN`. Read the user's answer and run exactly one of:

```bash
sh {baseDir}/meeting-voices.sh name voice-0007 "Sasha"     # a name (keep the user's spelling)
sh {baseDir}/meeting-voices.sh name voice-0007 me          # "me", "it's me", "это я"
sh {baseDir}/meeting-voices.sh skip voice-0007             # "skip", "don't know", "not sure", "no idea"
```

If the question carries a `suggest: <Name>` line and the user agrees ("yes", "да", "right", "👍",
"correct"), name the voice with exactly that suggested name. If they disagree ("no", "not him",
"нет"), record that the voice is NOT the suggested person - the recogniser learns from it - and, if
they gave no name, ask who it is:

```bash
sh {baseDir}/meeting-voices.sh not voice-0007 "Sasha"      # "no, that's not Sasha"
sh {baseDir}/meeting-voices.sh not voice-0007 me           # "that's not me", "это не я"
```

If they say "no, it's Petr", run `not` for the suggestion first, then `name` with Petr.

- Use the person's name as the user wrote it ("Саша" stays "Саша"). If they give extra detail
  ("Sasha from Acme"), pass just the name and mention the detail in your reply.
- If the answer is ambiguous ("maybe Petr?"), ask once to confirm before naming.
- If the reply has no `ref:` but the user names "voice #7" explicitly, use `voice #7` as the id
  (the script accepts `voice-0007`, `#7` or `7`).

## Uniting voices

When the user says two voices are the same person ("voice #12 is also Sasha's", "#12 and #7 are
the same", "voice #12 is me"), unite them - every meeting with either voice is relabelled:

```bash
sh {baseDir}/meeting-voices.sh merge voice-0012 voice-0007   # same person as voice #7
sh {baseDir}/meeting-voices.sh name voice-0012 Sasha         # same person as someone already named Sasha
sh {baseDir}/meeting-voices.sh name voice-0012 me            # it is the user
```

Splitting a single wrong recording out of a voice is done in the Meeting Sync app (voice details
→ ✂) or by clearing `speaker_N` in that meeting's Obsidian note; tell the user so if they ask.

## Other requests

```bash
sh {baseDir}/meeting-voices.sh list        # every voice: named people, the owner, anonymous voices
sh {baseDir}/meeting-voices.sh unknown     # anonymous voices still worth naming
```

## Using the result

The script prints one line. On success relay it briefly, e.g. "Got it — voice #7 is Sasha
(relabelled 3 meetings)." Lines starting with `⚠️` are failures: say so plainly and never claim
the name was saved. Naming merges automatically if that person is already known.
