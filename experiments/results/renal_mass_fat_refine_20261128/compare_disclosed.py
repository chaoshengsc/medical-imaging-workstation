"""Pair all known fixed starts against the previously signed 75a8efb baseline."""
import csv
import json
import statistics
import sys
from pathlib import Path
from score_disclosed_kidneys import PREVIOUS

METRICS=("tp","fp","fn","dice","upper_two_tp","upper_two_fp","upper_two_fn","upper_two_dice","uppermost_tp","uppermost_fp",
         "uppermost_fn","missed_superior_mm","extra_superior_mm","extra_inferior_mm","opposite_kidney_voxels")
def collect(files,allowed):
    records={}
    for file in files:
        with file.open() as stream:
            for row in csv.DictReader(stream):
                if row["method"] not in allowed:continue
                key=(row["case"],row["side"],float(row["seed_fraction"]),allowed[row["method"]])
                assert key not in records
                records[key]=row
    return records

def summarize(folder, baseline_folder=None):
    signed=PREVIOUS/"renal_original/verified_product"
    oldfiles=sorted(signed.glob("case_*.csv"))+[PREVIOUS/"holdout/renal_candidate.csv",PREVIOUS/"holdout/thick_supplement/renal_candidate.csv"]
    first_cold = {int(p.stem.split("_")[1]) for p in folder.glob("case_*.csv")} & {30,32,41,44}
    if first_cold:
        assert first_cold == {30,32,41,44}
        oldfiles.append(Path(__file__).parent/"holdout/renal_candidate.csv")
    if baseline_folder is None:
        old=collect(oldfiles,{"assisted":"default","all_optional":"all_optional","candidate_default":"default","candidate_all_optional":"all_optional"})
    else:
        old=collect(sorted(baseline_folder.glob("case_*.csv")),{"assisted":"default","all_optional":"all_optional"})
    new=collect(sorted(folder.glob("case_*.csv")),{"assisted":"default","all_optional":"all_optional"})
    assert old.keys()==new.keys() and len(new)==(392 if first_cold else 344)
    strata={}
    rows=[]
    with (Path(__file__).parent/"original/upper_anatomy.csv").open() as f:
        target={(r["case"],r["side"]) for r in csv.DictReader(f) if float(r["terminal_two_tumor_area_sum_mm2"])>=25 and float(r["terminal_two_tumor_fraction"])>=.10}
    first_tumor=set()
    if first_cold:
        with (Path(__file__).parent/"holdout/renal_eligibility.csv").open() as f:
            first_tumor={(r["case"],r["side"]) for r in csv.DictReader(f) if r["eligible"]=="True"}
    for k,a in new.items():
        q=old[k]
        assert int(q["seed_1based"])==int(a["seed_1based"]) and int(q["upper_two_reference_voxels"])==int(a["upper_two_reference_voxels"])
        row=dict(case=k[0],side=k[1],fraction=k[2],mode=k[3],upper_tumor=(k[:2] in target),first_cold_tumor=(k[:2] in first_tumor))
        for metric in METRICS:
            row["old_"+metric]=float(q[metric]) if q[metric] else None
            row["new_"+metric]=float(a[metric]) if a[metric] else None
        rows.append(row)
    with (folder/"paired_fixed_starts.csv").open("x",newline="") as f:
        w=csv.DictWriter(f,rows[0],lineterminator="\n");w.writeheader();w.writerows(rows)
    for mode in ("default","all_optional"):
        for name,ds in [("all_starts",rows),("original_30",[r for r in rows if int(r["case"][-5:])<30]),("first_cold_known_targets",[r for r in rows if r["first_cold_tumor"]]),("known_tumor_side",[r for r in rows if r["upper_tumor"]]),("target_00012",[r for r in rows if r["case"]=="case_00012" and r["side"]=="left"])]:
            subset=[r for r in ds if r["mode"]==mode]
            if not subset:continue
            out={}
            for metric in METRICS:
                xs=[(r["old_"+metric],r["new_"+metric]) for r in subset if r["old_"+metric] is not None and r["new_"+metric] is not None]
                delta=[y-x for x,y in xs]
                out[metric]=dict(n=len(xs),before_sum=sum(x for x,y in xs),after_sum=sum(y for x,y in xs),
                      increased=sum(d>1e-10 for d in delta),decreased=sum(d< -1e-10 for d in delta),mean_change=statistics.mean(delta))
            strata[mode+"_"+name]=out
    with (folder/"paired_summary.json").open("x") as f:json.dump(strata,f,indent=2)
    for key,vs in strata.items():
        if key.startswith("default_"):
            print(key, {metric:(int(vs[metric]["after_sum"]-vs[metric]["before_sum"]) if metric!="dice" else round(vs[metric]["mean_change"],6), vs[metric]["increased"],vs[metric]["decreased"]) for metric in ("tp","fp","fn","upper_two_tp","upper_two_fp","dice","extra_superior_mm")})

if __name__=="__main__": summarize(Path(sys.argv[1]),Path(sys.argv[2]) if len(sys.argv)>2 else None)
