"""Summaries of explicitly paired new patients. W/L/T is lower error or higher Dice as indicated."""
import argparse
import csv
import json
import statistics
from pathlib import Path


def paired(rows,metric,compare_to):
    by={}
    for row in rows:
        key=(row["case"],row["side"],row["seed_fraction"])
        by.setdefault(key,{})[row["method"]]=row
    deltas=[]
    for key,bundle in by.items():
        old=bundle[compare_to][metric];new=bundle["new_assisted"][metric]
        if not old or not new: continue
        old,new=float(old),float(new)
        improvement=(new-old) if metric in ("dice","recall","upper_two_dice","uppermost_dice","penultimate_dice","upper_two_recall") else (old-new)
        deltas.append(dict(case=key[0],side=key[1],seed_fraction=float(key[2]),old=old,new=new,
                           favorable_delta=improvement))
    best=max(d["favorable_delta"] for d in deltas)
    worst=min(d["favorable_delta"] for d in deltas)
    return dict(win=sum(d["favorable_delta"]>1e-12 for d in deltas),
                loss=sum(d["favorable_delta"]< -1e-12 for d in deltas),
                tie=sum(abs(d["favorable_delta"])<=1e-12 for d in deltas),missing=len(by)-len(deltas),
                mean_favorable_delta=statistics.mean(d["favorable_delta"] for d in deltas),
                best=[d for d in deltas if abs(d["favorable_delta"]-best)<=1e-12],
                worst=[d for d in deltas if abs(d["favorable_delta"]-worst)<=1e-12])


def kidneys(rows):
    out={}
    for group,z in (("all",None),("primary",.5),("lower",.25),("upper",.75)):
        scope=rows if z is None else [r for r in rows if float(r["seed_fraction"])==z]
        methods={}
        contrasts={}
        for method in ("local","native_model","native_parenchyma","old_assisted","previous_cap","new_assisted","new_all_optional"):
            rr=[r for r in scope if r["method"]==method]
            ds={k:[float(r[k]) for r in rr if r[k]!=""] for k in
                ("dice","recall","missed_superior_mm","extra_superior_mm","abs_superior_extent_mm","joint_superior_error_mm",
                 "missed_inferior_mm","extra_inferior_mm","upper_two_dice","uppermost_dice","penultimate_dice","upper_two_recall")}
            tp,fp,fn=(sum(int(r[k]) for r in rr) for k in ("tp","fp","fn"))
            methods[method]=dict(seed_runs=len(rr),used_prior=sum(r["used_model"]=="True" for r in rr),tp=tp,fp=fp,fn=fn,
                    macro={k:statistics.mean(v) if v else None for k,v in ds.items()},
                    max_mm={k:max(v) if v else None for k,v in ds.items() if k.endswith("mm")},
                    micro_dice=2*tp/(2*tp+fp+fn),micro_recall=tp/(tp+fn),
                    upper_two_counts={k:sum(int(r["upper_two_"+k]) for r in rr) for k in ("tp","fp","fn")},
                    contralateral_voxels=sum(int(r["opposite_kidney_voxels"]) for r in rr if r["opposite_kidney_voxels"]!=""))
            if method!="new_assisted":
                contrasts[method]={m:paired(scope,m,method) for m in ("dice","recall","missed_superior_mm","extra_superior_mm","abs_superior_extent_mm","joint_superior_error_mm","upper_two_dice","uppermost_dice","penultimate_dice","upper_two_recall")}
        out[group]=dict(methods=methods,new_vs=contrasts)
    return out


def adipose(rows):
    out={}
    for name in ("all","deep","skin_air","cavity_air"):
        rr=[r for r in rows if r["region"]==name]
        keys=("reference","old_tp","new_tp","old_fp","new_fp","old_fn","new_fn","fp_removed","fp_added","gt_lost","gt_recovered")
        sums={k:sum(int(r[k]) for r in rr) for k in keys}
        for stage in ("old","new"):
            tp,fp,fn=(sums[stage+"_"+k] for k in ("tp","fp","fn"))
            sums[stage+"_micro_dice"]=2*tp/(2*tp+fp+fn) if 2*tp+fp+fn else None
            sums[stage+"_macro_dice"]=statistics.mean(float(r[stage+"_dice"]) for r in rr if r[stage+"_dice"])
            sums[stage+"_macro_bias_cm2"]=statistics.mean(float(r[stage+"_area_bias_cm2"]) for r in rr)
        sums["fp_wlt"]=[sum(f(int(r["old_fp"])-int(r["new_fp"])) for r in rr)
                        for f in (lambda x:x>0,lambda x:x<0,lambda x:x==0)]
        sums["subjects_with_lost_gt"]=[int(r["public_subject"]) for r in rr if int(r["gt_lost"])>0]
        out[name]=sums
    return out


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("task",choices=["renal","fat"])
    ap.add_argument("source_csv",type=Path)
    ap.add_argument("output",type=Path)
    a=ap.parse_args()
    with a.source_csv.open() as f:
        rows=list(csv.DictReader(f))
    summary=(kidneys(rows) if a.task=="renal" else
             {name:adipose([row for row in rows if row["contrast"]==name])
              for name in dict.fromkeys(row["contrast"] for row in rows)})
    with a.output.open("x") as f:
        json.dump(summary,f,indent=2)
