# SPDX-License-Identifier: AGPL-3.0-only
"""Evaluate line suggestions (app.lines.suggest, the production code path) on real meetings.

Needs a copy of the meetings: $LINES_EVAL_DIR/jobs/<job>/{scribe.json, lines.emb.json} (lines.emb.json is
written by app.lines.embed_lines; embed every line once) and $LINES_EVAL_DIR/bank.json. Scenarios fold
several Scribe speakers into one (Scribe's own split, checked by content, is the truth), let the "user"
label k random lines of each hidden person, and count how many other lines are suggested correctly.
Usage: python tools/lines_eval.py <job B> <job D> (the two recordings of lines_eval.md). See lines_eval.md for results."""
import json, os, random, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dataclasses import replace
from app import voices, lines
from app.transcript import build_turns
ROOT = Path(os.environ.get("LINES_EVAL_DIR", "."))
bank = voices.VoiceBank(ROOT / "bank.json")

def scenario(job, mixed_into, mixed, label_k, persons, seeds=20, truth=None, pick=None, extra_label=None, quiet=False):
    """mixed: Scribe speakers shown as one speaker `mixed_into`; label_k: {true speaker: k lines the user labels};
    persons: {speaker number: bank person} for the classes (speaker numbers = true speakers)."""
    d = ROOT / "jobs" / job
    turns0=build_turns(json.load(open(d/"scribe.json")))
    emb=lines.load_cache(d)
    truth=truth or {}
    T=lambda i: truth.get(i, turns0[i].speaker)
    tot={"sug":0,"ok":0,"pool":0}; errs={}
    for seed in range(seeds):
        rnd=random.Random(seed)
        ovs=[]; labelled=set()
        for n,k in label_k.items():
            pool=[i for i,t in enumerate(turns0) if T(i)==n and t.speaker in mixed and t.end-t.start>=lines.MIN_LEARN_S and emb.get(lines.key(t.w0,t.w1))]
            if pick: pool=[i for i in pool if i in pick.get(n,pool)]
            for i in rnd.sample(pool,min(k,len(pool))):
                t=turns0[i]; labelled.add(i)
                ovs.append({"w0":t.w0,"w1":t.w1,"start":t.start,"end":t.end,"speaker":n if n!=mixed_into else mixed_into,"from":mixed_into,"by":"user"})
        turns=[]
        for i,t in enumerate(turns0):
            if i in labelled: turns.append(replace(t,speaker=next(o["speaker"] for o in ovs if o["w0"]==t.w0),by="user"))
            elif t.speaker in mixed: turns.append(replace(t,speaker=mixed_into))
            else: turns.append(t)
        v={"speakers":{n:{"person":p} for n,p in persons.items()},"line_overrides":ovs}
        res=lines.suggest(bank, job, v, turns, emb)
        for it in res["items"]:
            for r in it["lines"]:
                i=next(j for j,t in enumerate(turns0) if t.w0==r["w0"])
                tot["sug"]+=1
                if T(i)==it["speaker"]: tot["ok"]+=1
                else: errs[(i,it["speaker"])]=errs.get((i,it["speaker"]),0)+1
        tot["pool"]+=sum(1 for i,t in enumerate(turns0) if i not in labelled and t.speaker in mixed and T(i) in label_k and T(i)!=mixed_into and t.end-t.start>=lines.MIN_SUGGEST_S)
    p=tot["ok"]/max(tot["sug"],1); r=tot["ok"]/max(tot["pool"],1)
    print(f"   suggested {tot['sug']/seeds:5.1f}/run, precision {p:.3f}, recall {r:.3f}")
    if not quiet:
        for (i,b),c in sorted(errs.items(),key=lambda x:-x[1])[:8]:
            t=turns0[i]; print(f"      {c}/{seeds} line {i} S{T(i)}->S{b} {t.end-t.start:.1f}s {t.text[:100]}")
    return p,r,tot["sug"]/seeds

if __name__=="__main__":
    B, D = sys.argv[1:3]
    grid=[(0.40,0.05),(0.45,0.10),(0.50,0.10),(0.55,0.10),(0.50,0.15),(0.60,0.10)]
    for sc,mg in grid:
        lines.SUGGEST_SCORE, lines.SUGGEST_MARGIN = sc, mg
        print(f"=== SCORE {sc} MARGIN {mg}")
        for k in (2,3,5):
            print(f" [B1] B: owner (S2) swallowed S1 + S3; label {k} each; owner anchored")
            scenario(B,2,{1,2,3},{1:k,3:k},{2:"owner",1:None,3:None},quiet=k!=3)
            print(f" [D1] D: owner (S1) swallowed S4; label {k}; owner anchored")
            scenario(D,1,{1,4},{4:k},{1:"owner",4:None},quiet=k!=3)
            print(f" [D2] D: anonymous S7 swallowed S8 (no anchor); label {k} of S8")
            scenario(D,7,{7,8},{8:k},{7:None,8:None},quiet=k!=3)
            print(f" [D3] D: anonymous S7 swallowed S8; label {k} of S8 and {k} of S7")
            scenario(D,7,{7,8},{8:k,7:k},{7:None,8:None},quiet=True)
            print(f" [D4] D: anonymous S4 swallowed S5,S6 (no anchor); label {k} of S5 and S6")
            scenario(D,4,{4,5,6},{5:k,6:k},{4:None,5:None,6:None},quiet=k!=3)
