"""Descriptive comparison of first and prospectively registered replication cohorts."""
import argparse
import csv
import json
import statistics
from pathlib import Path
from summarize_paired import kidneys


def table(path):
    with path.open() as f:
        return list(csv.DictReader(f))


def write_csv(path,rows):
    with path.open("x",newline="") as f:
        w=csv.DictWriter(f,rows[0]);w.writeheader();w.writerows(rows)


def consistency(records,scope_key):
    by={}
    for r in records:
        key=tuple(r[k] for k in scope_key)
        by.setdefault(key,{}).setdefault(r["method"],[]).append(r)
    rows=[]
    for entity,methods in by.items():
        for comp in ("local","native_model","old_assisted"):
            old,new=methods[comp],methods["new_assisted"]
            assert {(r["case"],r["side"],r["seed_fraction"]) for r in old}=={(r["case"],r["side"],r["seed_fraction"]) for r in new}
            for metric in ("dice","recall","joint_superior_error_mm","missed_superior_mm","extra_superior_mm","uppermost_dice","upper_two_dice"):
                aa=[float(r[metric]) for r in old if r[metric]!=""]
                bb=[float(r[metric]) for r in new if r[metric]!=""]
                earlier=statistics.mean(aa) if aa else None
                later=statistics.mean(bb) if bb else None
                pos=(later-earlier if metric in ("dice","recall","uppermost_dice","upper_two_dice") else earlier-later) if aa and bb else None
                rows.append({**dict(zip(scope_key,entity)), "seed_runs":len(new),"comparator":comp,"metric":metric,
                             "previous_mean":earlier,"new_mean":later,"favorable_change":pos,
                             "paired_direction":("missing" if pos is None else "improved" if pos>1e-12 else "worse" if pos< -1e-12 else "tie")})
    return rows


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("group1",type=Path)
    ap.add_argument("group2",type=Path)
    ap.add_argument("output_dir",type=Path)
    args=ap.parse_args();a,b,output=args.group1,args.group2,args.output_dir
    x=table(a/"renal_five_paired.csv");y=table(b/"renal_five_paired.csv")
    assert {k["case"] for k in x}.isdisjoint(k["case"] for k in y)
    r1=json.loads((a/"renal_release.json").read_text());r2=json.loads((b/"renal_release.json").read_text())
    assert r1["candidate_sha256"]==r2["candidate_sha256"]
    rows=[dict(group=n,**r) for n,group in (("first",x),("replication",y)) for r in group]
    output.mkdir(exist_ok=True)
    write_csv(output/"renal_all_paired.csv",rows)
    with (output/"renal_all_summary.json").open("x") as f:
        json.dump(dict(scope="Descriptive pooling. Group 2 was added after Group 1 concentrated its superior-pole improvement in a single patient; identical algorithm was frozen throughout. Patients, not sides or seed positions, are independent.",candidate_sha256=r1["candidate_sha256"],pooled=kidneys(rows)),f,indent=2)
    patient=[];side_rows=[]
    for label,scope in (("all_seeds",rows),("central",[r for r in rows if float(r["seed_fraction"])==.5])):
        patient += [dict(seed_scope=label,**r) for r in consistency(scope,("group","case"))]
        side_rows += [dict(seed_scope=label,**r) for r in consistency(scope,("group","case","side"))]
    write_csv(output/"renal_patient_units.csv",patient);write_csv(output/"renal_side_units.csv",side_rows)
    fx=table(a/"renal_full_volume.csv");fy=table(b/"renal_full_volume.csv")
    write_csv(output/"renal_full_volume_pooled.csv",[dict(group=n,**r) for n,gg in (("first",fx),("replication",fy)) for r in gg])


if __name__=="__main__":
    main()
