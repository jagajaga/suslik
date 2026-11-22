# Line suggestions: evaluation (2026-10-11)

After the user says who spoke a few lines of a speaker Scribe mixed up, `app/lines.py:suggest` offers
other lines of that original speaker that clearly sound like someone the user labelled. Nothing is
applied without the user. Harness: `tools/lines_eval.py` (calls the production `suggest`).

## Data and method

- **Recording B** (indoors, noisy, 8 min, 109 lines, 3 Scribe speakers: the owner and two others,
  X and Y). By content Scribe's split is right (one question, line 9, is debatable), so it serves
  as truth: the three speakers are folded into the owner's speaker, as if Scribe had swallowed the two
  others - the failure this feature is for.
- **Recording D** (outdoors, wind, 42 min, 606 lines, 8 Scribe
  speakers). Folded pairs: owner + another speaker (S1+S4); two anonymous speakers (S7+S8);
  S4 + two quieter voices (S4+S5+S6).
- Every line embedded once (≤10 s windows, ≤30 s per line, ReDimNet2+ + TitaNet fused): 69 of 109 and
  314 of 606 lines are ≥1.5 s (shorter lines are never suggested). Embedding took 49 s and 184 s on 4
  threads.
- The "user" labels k random lines (≥2 s) of each hidden person; 20 random draws per setting. The
  owner competes through their Telegram voice notes and confirmed samples from *other* meetings.
- Precision = suggested lines whose true speaker is the suggested one; recall = share of the hidden
  person's other lines (≥1.5 s) that were suggested.

## Results (k = 3 labelled lines per person)

| threshold (score / margin) | B: owner swallowed 2 | D: owner + S4 | D: 2 anonymous | D: 3 quiet voices |
|---|---|---|---|---|
| 0.40 / 0.05 | 30.8 lines/run, P 0.92, R 0.83 | 17.8, P 0.92, R 0.15 | 6.5, P 1.00, R 0.44 | 8.7, P 0.34, R 0.21 |
| 0.45 / 0.10 | 29.3, P 0.93, R 0.80 | 7.9, P 0.89, R 0.07 | 5.2, P 1.00, R 0.35 | 4.8, P 0.44, R 0.15 |
| **0.50 / 0.10** (chosen) | **24.9, P 0.96, R 0.71** | **3.1, P 0.90, R 0.03** | **4.2, P 1.00, R 0.28** | **3.9, P 0.40, R 0.11** |
| 0.55 / 0.10 | 21.9, P 0.96, R 0.62 | 1.1, P 0.87, R 0.01 | 2.8, P 1.00, R 0.18 | 2.0, P 0.39, R 0.06 |
| 0.60 / 0.10 | 19.6, P 0.95, R 0.55 | 0.4, P 0.88, R 0.00 | 1.8, P 1.00, R 0.12 | 0.5, P 1.00, R 0.03 |

With k = 2: B 23.8 lines, P 0.95; with k = 5: 29.0 lines, P 0.91 (more exemplars recall more,
slightly less precisely). Margin above 0.10 changed nothing measurable.

By line length (chosen thresholds, B): 1.5-2 s lines P 1.00 (3.3/run), 2-3 s P 0.99, ≥3 s P 0.94.

**Wrong suggestions, read by content.** B: line 9 (a question)
offered as X's in 17 of 20 draws - it is a question *to* X, so a real error.
D owner + S4: lines 130/132/140 (the owner talking) offered as S4's in 1-4
of 20 draws. D three quiet voices: S5 and S6 are confused with each other most of the time (both
quiet, off-mic, short lines) - P 0.40 there, which is why the thresholds are not lower.

**A real mix in recording D.** By content Scribe's S4 holds two voices. Labelling four lines of the
second voice (251, 252, 119, 121) and two of the first: no suggestions at the chosen thresholds; at
0.40 / 0.05 two (122, 124, short lines next to them - plausible, not certain). Those lines are short and
windy; the voices do not separate cleanly here.

## Choice

`SUGGEST_SCORE = 0.50`, `SUGGEST_MARGIN = 0.10`, lines ≥1.5 s. Indoors with clear voices (B) one
tap gets ~70% of the hidden lines at ~96% precision; outdoors it mostly stays quiet rather than guessing.
Errors cost the user a review, never a silent change - the app shows the lines before applying.
