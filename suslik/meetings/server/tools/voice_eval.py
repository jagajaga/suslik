# SPDX-License-Identifier: AGPL-3.0-only
"""Measure voice recognition on a copy of the production data (read-only). See voice_eval.md.

    rsync/scp a copy first, e.g. into ./eval-data:
      ssh <your-server> 'cd <SUSLIK_MEETINGS_HOME>/data && tar czf - voices/bank.json jobs/*/voices.json \\
        jobs/*/meta.json jobs/*/scribe.json jobs/*/summary.json' | tar xzf - -C eval-data
    python tools/voice_eval.py eval-data [--json out.json] [--set AUTO_DISCOUNT=0.05 ...] [--quick]

Protocols (app/voice_eval.py):
  loo       leave-one-out (and same-meeting-out) over gold (user-confirmed) and silver labels
  replay    the same in time order; every false accept is answered "not <person>" and later queries see it
  drift     a recurring anonymous voice wrongly auto-learned into the owner, then one "not me" answer
  linking   recurring anonymous voices still find themselves (guards against matching less)
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import voice_eval, voices  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data", type=Path, help="a COPY of the server's data dir (voices/bank.json, jobs/)")
    ap.add_argument("--json", type=Path)
    ap.add_argument("--set", action="append", default=[], help="override a voices.py constant, NAME=VALUE")
    ap.add_argument("--quick", action="store_true", help="loo only")
    ap.add_argument("--no-clean", action="store_true", help="answers add negatives but never clean (ablation)")
    args = ap.parse_args()
    for kv in args.set:
        k, v = kv.split("=", 1)
        if not hasattr(voices, k):
            sys.exit(f"voices.{k} does not exist")
        setattr(voices, k, float(v))
    bank = json.loads((args.data / "voices" / "bank.json").read_text())
    people = bank["people"]
    owner = people.get(voices.OWNER_ID, {}).get("name") or "Me"
    jobs = voice_eval.load_jobs(args.data / "jobs", people)
    queries = voice_eval.labelled_queries(people, jobs)
    truth = {q.source: q.truth for q in queries}
    out: dict = {"queries": {"gold": sum(q.tier == "gold" for q in queries),
                             "silver": sum(q.tier == "silver" for q in queries)}}
    t = time.time()
    loo = voice_eval.evaluate(people, queries, owner)
    out["loo"] = {"gold": loo.summary("gold"), "all": loo.summary()}
    out["loo_errors"] = [{k: r[k] for k in ("source", "tier", "truth", "not", "got", "outcome", "top")}
                         for r in loo.rows if r["outcome"] not in ("correct", "ok")]
    if not args.quick:
        rep = voice_eval.evaluate(people, queries, owner, replay=True, clean=not args.no_clean)
        out["replay"] = {"gold": rep.summary("gold"), "all": rep.summary()}
        out["replay_answers"] = [{"source": r["source"], "got": r["got"],
                                  "cleaned": [(c, truth.get(c)) for c in r["cleaned"]]} for r in rep.rows if "cleaned" in r]
        rows = voice_eval.drift(people, voices.OWNER_ID, owner, clean=not args.no_clean, truth=truth)
        out["drift"] = {"voices": len(rows),
                        "false_accepts_before": sum(r["before"] == voices.OWNER_ID for r in rows),
                        "false_accepts_after": sum(r["after"] == voices.OWNER_ID for r in rows),
                        "injected": sum(r["injected"] - 1 for r in rows),  # the answered one leaves anyway
                        "cleaned_injected": sum(r["cleaned_injected"] for r in rows),
                        "cleaned_own": sum(r["cleaned_own"] for r in rows),
                        "cleaned_own_labelled_owner": sum(r["cleaned_own_labelled"] for r in rows)}
        out["linking"] = voice_eval.linking(people, owner)
    out["seconds"] = round(time.time() - t, 1)
    if args.json:
        args.json.write_text(json.dumps(out, indent=1, ensure_ascii=False))
    print(table(out))


def table(out: dict) -> str:
    def pct(x):
        return "-" if x is None else f"{100 * x:.2f}%"
    lines = [f"labelled queries: {out['queries']['gold']} gold, {out['queries']['silver']} silver", "",
             "| protocol | labels | queries | top-1 accuracy | false accepts | false rejects | EER | answers | cleaned |",
             "|---|---|---|---|---|---|---|---|---|"]
    for proto in ("loo", "replay"):
        for tier in ("gold", "all"):
            s = out.get(proto, {}).get(tier)
            if s:
                lines.append(f"| {proto} | {tier} | {s['queries']} | {pct(s['accuracy'])} | {s['false_accepts']} | "
                             f"{s['false_rejects']} | {pct(s['eer'])} | {s.get('answers', 0)} | {s.get('cleaned', 0)} |")
    if "drift" in out:
        d = out["drift"]
        lines += ["", f"drift: {d['voices']} voices, owner false accepts {d['false_accepts_before']} -> "
                  f"{d['false_accepts_after']} after one answer; cleaned {d['cleaned_injected']}/{d['injected']} "
                  f"wrong samples, {d['cleaned_own']} of the owner's own ({d['cleaned_own_labelled_owner']} labelled owner)"]
    if "linking" in out:
        lk = out["linking"]
        lines.append(f"linking: {lk['same']}/{lk['samples']} recurring-voice samples find their voice "
                     f"({lk['other']} another, {lk['unmatched']} none)")
    return "\n".join(lines)


if __name__ == "__main__":
    main()
