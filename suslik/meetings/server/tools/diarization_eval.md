# Diarization: Scribe threshold + merging with our voice models (evaluation, 2026-10-10)

Recording ids (R1-R11, M1-M10) stand in for real job ids; the conditions are described only by their acoustics.

Problem: recordings with 3+ people often came out as 2 speakers (e.g. recording R1, a noisy room). We only sent `diarize=true` (Scribe's default `diarization_threshold`
is ~0.22). Plan: ask Scribe to over-segment, then merge back fragments of one voice with the
fused ReDimNet2+/TitaNet clip voiceprints.

Script: `tools/diarization_eval.py` (runs in the server image on the deploy host, data/models/vault
mounted read-only, the voice bank is loaded but never saved, and the meeting's own bank samples are
removed so it cannot match itself). There are no gold labels. Every verdict below comes from reading
the transcripts (who says what, names, who answers whom) plus the embedding similarities.

## 1. Scribe threshold

`diarization_threshold` must be **>= 0.1** (the API rejects 0.05 with HTTP 422). Tested: the default
(existing `scribe.json`), 0.15 (bar only) and 0.10.

| Recording | Conditions | min | Default: speakers (s each) | 0.10: speakers (s each) | 0.10 + merge | Verdict | Confidence |
|---|---|---|---|---|---|---|---|
| R1 | noisy room, 3 voices | 8.0 | 2 (166/120); 0.15: still 2 | **3** (157/115/14) | 3 | 0.10 finds the third voice: short lines of its own that the others answer. A distinct voice (similarity 0.13/0.23 to the others) | high |
| R2 | outdoors, 3 voices | 12.7 | 3 (286/53/65); S1 holds both sides of a dialogue (two voices) | 4 (117/52/79/135) | **3** (252/52/79) | 0.10 separates the dialogue. Owner fragments S1 (first 6 min) and S4 (rest) merged: both match the owner, similarity 0.73, never overlap. S2/S3 (both near one anonymous voice, 0.50 to each other) kept apart | improvement: high; whether S2 and S3 are one person: low |
| R3 | outdoors, 4 voices | 6.7 | 4 (66/117/13/44) | 4 (68/111/16/47) | 4 | same people; one owner line moves from S2 to the owner | medium |
| R4 | outdoors, 3 voices | 7.4 | 3 (58/171/14) | 3 (64/167/17) | 3 | same | high |
| R5 | outdoors, 4 voices | 8.0 | 4 (82/110/24/34) | 4 (112/81/27/20) | 4 | same people (numbering changes) | medium |
| R6 | noisy room, 3 voices (one leaves, one arrives) | 16.6 | 3 (324/99/221) | 3 (309/111/216) | 3 | same | high |
| R7 | noisy room, 2 + a brief third voice | 12.3 | 3 (321/94/39) | 3 (323/93/32) | 3 | same; the brief third voice stays separate | high |
| R8 | 2 voices, quiet room | 7.4 | 2 | 2 | 2 | no spurious split | high |
| R9 | 2 voices, quiet room | 6.6 | 2 | 2 | 2 | no spurious split | high |
| R10 | call, one side audible | 7.7 | 1 | 1 | 1 | no spurious split | high |
| R11 | monologue | 7.8 | 1 | 1 | 1 | no spurious split | high |

Conclusions:

- **0.10 fixed both under-segmented recordings** (R1: missing third person; R2: two people
  in one speaker). It never hurt the other nine, and it did not split a single 2-person conversation
  or monologue. 0.15 was not enough for R1.
- At 0.10 Scribe over-split only once in 11 recordings (the owner in two halves of R2),
  and the merge step fixed it.
- **Default: `SCRIBE_DIARIZATION_THRESHOLD=0.10`** (the minimum allowed). Confidence medium-high: 11
  recordings, 2 of them under-segmented at the default.

## 2. Within-meeting merge

### Calibration (free: stored clip voiceprints of all 229 processed meetings)

Same voice = two halves of one Scribe speaker's clips. Different = two Scribe speakers of one
meeting (mostly different people; the high tail includes Scribe over-splits).

| clips per side | same: p5 / median | different: median / p95 / p99 | same recall / different pairs at 0.60 |
|---|---|---|---|
| 3 | 0.28 / 0.65 | 0.17 / 0.38 / 0.56 | 0.61 / 2 of 563 |
| 4 | 0.39 / 0.71 | 0.20 / 0.48 / 0.64 | 0.77 / 7 of 525 |
| 6 | 0.50 / 0.73 | 0.24 / 0.47 / 0.66 | 0.86 / 9 of 409 |

Within one meeting, everyone shares the room and the microphone, so different people overlap with
the same voice far more than across meetings.

### Rules, and what each one fixed (sweep: the merge run on every meeting's default speakers)

1. Naive first version (similarity >= 0.60, or both confidently the same bank person at >= 0.45):
   **16 merges in 12 meetings, at least 3 clearly wrong.** Examples: two speakers answering each other
   (M1, similarity 0.72); two speakers who address each other by name (M2, 0.75); another voice folded
   into the owner (M3).
2. Added vetoes, which are what the final code does:
   - **They talk to each other**: A-B-A turn exchanges within 20 s per turn of the quieter speaker >= 0.5.
     Conversation partners score 0.95-1.9; over-split fragments score 0-0.33.
   - **The bank tells them apart**: one scores >= 0.62 against some bank person and the other < 0.45.
   - **Different known people**: each confidently matches a different person.
   - **Short speakers are never merged**: fewer than 3 voiceprint windows (each >= 2 s).
3. Merge routes:
   - Both confidently match **the owner or a user-named person** (learn-level score with margin)
     and similarity >= 0.50. Anonymous bank voices are excluded: one of them turned out to be
     two people.
   - Similarity >= 0.60 **and** they speak in different parts of the meeting (span overlap <= 0.2).
     Scribe relabels one person between chunks; two similar-sounding people in a room speak
     all along.

Final sweep: **8 merges in 8 of 229 meetings.** In 6 the summarizer had independently written
"same voice / split by diarization": M4-M8 and M3 (S4).
1 is plausible (M9, one anonymous voice, the two never overlap in time). 1 is unclear
(M10 S5 with the owner: they never exchange turns). Every merge known to be
wrong is now vetoed. On the 0.10 dev set the only merge is the owner in R2.
Confidence in precision: medium-high. Recall is deliberately modest: three more meetings
also look like splits to the summarizer and stay unmerged.

Thresholds (in `app/voices.py`): `SAME_VOICE=0.60`, `SPAN_OVERLAP=0.20`, `SAME_VOICE_KNOWN=0.50`,
`MIN_MERGE_CLIPS=3`, `STRONG=0.62`/`CLEARLY_NOT=0.45`, `EXCHANGES=0.5` within `EXCHANGE_GAP_S=20`.
Decisions and near misses are logged per meeting in `voices.json` (`merged_speakers`,
`kept_separate`, with Scribe's speaker ids).

## 3. Splitting a speaker that holds two voices: not implemented

Best 2-way split of a speaker's window voiceprints (exhaustive over <= 12 clips, gap = within minus
between similarity). The known mixture (R2, default S1, two voices) scores 0.27, lower than
several single-voice speakers with music or noise clips (up to 0.49). The signal does not separate
mixtures from noisy single speakers. The lower Scribe threshold fixes the known mixture anyway.

## 4. Cost

New Scribe audio for this evaluation: 93.4 min at 0.10 (8 recordings 68.8 + 2 more 24.6; the
0.05 attempt was rejected and not billed). R1's 0.10/0.15 runs (16 min) were done before
this work. The threshold does not change the price.

## Reproduce

```sh
# on the deploy host, code synced to /tmp/diar/code, see the docstring of diarization_eval.py
run.sh fetch JOB... --threshold 0.10      # costs credits, cached
run.sh eval JOB... --threshold 0.10       # speakers, seconds, similarities, merges, sample lines
run.sh calibrate                          # table above
run.sh sweep                              # merges on every meeting's default speakers
run.sh mixtures JOB...                    # the split experiment
```
