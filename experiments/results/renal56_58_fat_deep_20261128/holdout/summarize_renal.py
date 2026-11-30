"""Paired reporting by seed and by independent patient. Gains and losses remain visible."""
import csv
import json
from pathlib import Path
import sys
import statistics

METRICS_HIGH=("dice","recall","full_dice","upper_two_dice","uppermost_dice","tumor_nonseed_recall")
METRICS_LOW=("fp","fn","missed_superior_mm","extra_superior_mm","joint_superior_error_mm","tumor_nonseed_fn")
TRACKED=METRICS_HIGH+METRICS_LOW


def rows(path):
    with path.open() as f:return list(csv.DictReader(f))


def pooled(rs):
    mask=lambda k:[float(r[k]) for r in rs if r[k]!=""]
    data={k:statistics.mean(mask(k)) if mask(k) else None for k in TRACKED}
    counts=("tp","fp","fn","full_tp","full_fp","full_fn","upper_two_tp","upper_two_fp","upper_two_fn",
            "uppermost_tp","uppermost_fp","uppermost_fn","tumor_nonseed_ref","tumor_nonseed_tp","tumor_nonseed_fn",
            "cyst_nonseed_ref","cyst_nonseed_tp","cyst_nonseed_fn","opposite_kidney_voxels")
    data.update({"sum_"+k:sum(int(x[k]) for x in rs if x[k]!="") for k in counts})
    for k in ("missed_superior_mm","extra_superior_mm","missed_inferior_mm","extra_inferior_mm"):
        data["max_"+k]=max(mask(k)) if mask(k) else None
    return data


def paired(new,old):
    index=lambda x:(x["case"],x["side"],x["seed_fraction"])
    previous={index(v):v for v in old}
    assert {index(v) for v in new}==set(previous)
    result={}
    for k in TRACKED:
        delta=[]
        sign=1 if k in METRICS_HIGH else -1
        for v in new:
            w=previous[index(v)]
            if v[k]=="" or w[k]=="":continue
            a,b=float(w[k]),float(v[k])
            delta.append((index(v),a,b,(b-a)*sign))
        if not delta:result[k]=None;continue
        best=max(delta,key=lambda z:z[-1]);worst=min(delta,key=lambda z:z[-1])
        result[k]=dict(win=sum(z[-1]>1e-12 for z in delta),loss=sum(z[-1]<-1e-12 for z in delta),
                       tie=sum(abs(z[-1])<=1e-12 for z in delta),compared=len(delta),mean_favorable_delta=statistics.mean(z[-1] for z in delta),
                       best=dict(case_side_seed=best[0],previous=best[1],new=best[2],favorable_delta=best[3]),
                       worst=dict(case_side_seed=worst[0],previous=worst[1],new=worst[2],favorable_delta=worst[3]))
    return result


def main():
    path=Path(sys.argv[1])
    data=rows(path/"renal_baseline.csv")+rows(path/"renal_candidate.csv")
    scopes={"all_seeds":data,"primary":[r for r in data if float(r["seed_fraction"])==.5]}
    cases=sorted({r["case"] for r in data})
    for case in cases:
        scopes[case]=[r for r in data if r["case"]==case]
    summary={}
    for key,ds in scopes.items():
        groups={name:[r for r in ds if r["method"]==name] for name in set(r["method"] for r in ds)}
        contrast={name:paired(groups["candidate_default"],rs) for name,rs in groups.items() if name!="candidate_default"}
        summary[key]=dict(methods={name:pooled(rs) for name,rs in groups.items()},candidate_default_vs=contrast)
    with (path/"renal_paired_summary.json").open("x") as f:json.dump(summary,f,indent=2)


if __name__=="__main__":main()
