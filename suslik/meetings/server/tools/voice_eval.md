# Voice recognition: learning from "this is X / this is not X" (evaluation, 2026-10-11)

Script: `tools/voice_eval.py` (core: `app/voice_eval.py`, tested in `tests/test_voice_feedback.py`).
It runs on a **copy** of the production data (`voices/bank.json`, `jobs/*/{voices,meta,scribe,summary}.json`)
and never writes to it.

## Labels

There are very few user labels yet: the owner's Telegram voice notes and a few meeting speakers
people the user named (person A ×2, person B, person C), no splits. So two tiers:

- **gold** (user-confirmed): voice notes, `confirmed` samples, every sample of a user-named person,
  split-off samples (`not`), stored negatives. 18 queries.
- **silver** (owner-centred, not decided by the score being tested): meeting speakers the bank put on the
  owner with score ≥ 0.75 are the owner (148); speakers who hold a conversation with a labelled speaker
  (A-B-A turn exchanges ≥ 0.5, as in the fragment merge) are not that person; speakers the summarizer
  named someone else *from what was said* (evidence other than "recognised by voice") are not the owner
  (184 "not the owner" queries). At 0.70 two owner labels were wrong on reading the transcripts
  (the transcripts show another speaker), hence 0.75. One silver negative is doubtful:
  speaker Q2 (the summarizer and the transcript disagree).

Leakage: a query is matched with its own sample **and every other sample of the same meeting** removed
(same room, same microphone, often a fragment of the same speaker). Matching is the production rule
(`VoiceBank.ranked` + `decide`: MATCH 0.55, margin 0.08 over a runner-up above 0.55).

Protocols:

- **loo**: leave-one-out over all labelled queries. EER over trials (genuine: query vs its person;
  impostor: query vs every other person with a voiceprint).
- **replay**: the same in time order; every false accept is answered "not <person>" (a negative, plus
  cleaning) and later queries see it.
- **drift**: for each of the 21 recurring anonymous voices (≥ 3 meetings), all but its last meeting
  sample are wrongly auto-learned into the owner; is the held-out meeting a false accept? Then one
  "not me" on the first injected sample; is it still? How many wrong samples does cleaning remove,
  and how many of the owner's own?
- **linking**: recurring anonymous voices still find themselves (guards against matching less).

## Baseline (main before this change)

| protocol | labels | queries | accuracy | false accepts | false rejects | EER |
|---|---|---|---|---|---|---|
| loo | gold | 18 | 100% | 0 | 0 | 0.07% |
| loo | gold+silver | 350 | 100% | 2 | 0 | 0.54% |

drift: owner false accepts **9/21 → 7/21** after one "not me" (a split only removes that sample);
0/72 wrong samples removed. linking: 132/136.

The two loo false accepts are speaker Q1 (another person per the summarizer, owner 0.69) and the doubtful Q2.

## Changes, each against the numbers

| change | loo gold+silver EER | drift FA before → after | cleaned (wrong / owner's) | adopted |
|---|---|---|---|---|
| baseline | 0.54% | 9 → 7 | 0 / 0 | |
| confirmed clips first under the 400-clip cap (voice notes were cut off by heavier meeting samples; owner notes' lowest genuine score 0.62 → 0.67) | 0.06% | 8 → 7 | 0 / 0 | yes |
| + auto-learned clips count 0.10 less for people with confirmed samples (`AUTO_DISCOUNT`) | 0.08% | **5** → 4 | 0 / 0 | yes (0.03: 7, 0.06: 6 before) |
| + negatives veto (`NEGATIVE_MARGIN` 0) | 0.08% | 5 → **1** | 0 / 0 | yes |
| + cleaning, first version (compare with confirmed samples only) | 0.08% | 5 → 1 | 64 / 0 in drift, but **38 owner samples and 3 false rejects** in replay after the doubtful answer | no |
| + cleaning, two-pass (confirmed, then the unsuspected rest of other meetings) | 0.08% | 5 → 1 | 64 / 0; replay: 4 owner samples | |
| + `CLEAN_MARGIN` 0.05 | 0.08% | 5 → 1 | **62 / 0**; replay: 0 | yes |

All variants: loo accuracy 100%, false rejects 0, linking 132/136.

Negatives margin (single negative vs the owner's genuine queries; recall: other meetings of the same
anonymous voice that score ≥ 0.5 against the owner):

| margin | false vetoes of the owner | veto recall (owner-like) |
|---|---|---|
| -0.10 | 0% | 10% |
| 0.00 | 0% | 40% |
| +0.05 | 0% | 51% |

The closest any negative came to vetoing a genuine owner query was 0.094 (the doubtful Q2), so
0.00 keeps a 0.09 safety margin; +0.05 made no difference in replay or drift.

Rejected:

- **AS-norm** (adaptive s-norm, top-20 cohort of the other people in the bank): EER 0.54% → 0.02% on the
  old scores (it demotes "hub" voices, e.g. one made of two fragments of one noisy meeting, that score
  0.6-0.7 against many people), but no decision changed (accuracy, false accepts, false rejects equal; one
  extra open-set false accept at z ≥ 3), it costs 8× the scoring time, and it would move every threshold
  (match, learn, merge, the fragment merge) into a new space. The margin rule already handles the hubs.
- **Per-person thresholds**: only the owner has enough confirmed data. Their impostor tail (0.76 doubtful,
  0.69 Q1) overlaps the genuine tail (voice notes 0.66-0.67): a threshold that stops both rejects
  voice notes. Negatives fix exactly these cases locally instead.
- **Confirmed weight in the centroid** (×3): no change in any number.

## After deploy (fresh production copy, 20 gold + 332 silver queries)

| code | loo gold: acc / FA / FR / EER | loo gold+silver: acc / FA / FR / EER | drift FA before → after | cleaned | linking |
|---|---|---|---|---|---|
| main before (#22) | 100% / 0 / 0 / 0.08% | 100% / 2 / 0 / 0.53% | 9 → 7 | 0/72 | 132/136 |
| deployed (#23) | 100% / 0 / 0 / 0.03% | 100% / 2 / 0 / 0.08% | 5 → 1 | 62/72, 0 owner | 132/136 |

No answers have been stored yet (`negatives` empty), so the remaining two false accepts are first-time
errors waiting for a "not me". Questions: one voice (likely Q1, the owner-like voice above) and
another (uncertainty 0.69) moved into the top six of "to name"; the top four are unchanged.

## Reproduce

```sh
mkdir -p eval-data && ssh <your-server> 'cd <SUSLIK_MEETINGS_HOME>/data && tar czf - voices/bank.json \
  jobs/*/voices.json jobs/*/meta.json jobs/*/scribe.json jobs/*/summary.json' | tar xzf - -C eval-data
python tools/voice_eval.py eval-data --json out.json            # all protocols, ~1 min
python tools/voice_eval.py eval-data --set AUTO_DISCOUNT=0 --no-clean   # ablations
```
