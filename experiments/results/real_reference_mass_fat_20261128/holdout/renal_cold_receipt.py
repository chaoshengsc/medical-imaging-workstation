"""Join independent consecutive and thickness-defined groups without changing either score file."""
from collections import Counter
import csv, json, sys
from pathlib import Path
from itertools import groupby
from summarize_renal import pooled, paired

def read(p):
    with p.open() as f: return list(csv.DictReader(f))
def main(r):
    paths={"consecutive":r,"preregistered_5mm":r/"thick_supplement"}
    ds={k:read(v/"renal_baseline.csv")+read(v/"renal_candidate.csv") for k,v in paths.items()}
    ds["pooled"]=ds["consecutive"]+ds["preregistered_5mm"]
    for case in sorted(set(q["case"] for q in ds['pooled'])):ds[case]=[q for q in ds['pooled'] if q['case']==case]
    b={k:read(v/"renal_candidate_branch.csv") for k,v in paths.items()}
    ch={k:read(v/"renal_changed_voxels.csv") for k,v in paths.items()}
    o={k:read(v/"renal_candidate_optional.csv") for k,v in paths.items()}
    output={}
    for k,rs in ds.items():
        groups={name:[row for row in rs if row['method']==name] for name in sorted(set(row['method'] for row in rs))}
        assert len(groups)==6 and len(set(len(x) for x in groups.values()))==1
        subset=set(x['case'] for x in rs)
        branches=[q for values in b.values() for q in values if q['case'] in subset]
        changed=[q for values in ch.values() for q in values if q['case'] in subset]
        opts=[q for values in o.values() for q in values if q['case'] in subset]
        keys=lambda q:dict(case=q['case'],side=q['side'],fraction=float(q['seed_fraction']),source_1based=int(q['seed_1based']))
        details={}
        for mode in ("default","all_optional"):
            c=[q for q in changed if q["mode"]==mode]
            changes={m:sum(int(q[m]) for q in c) for m in ('gained_tp','lost_tp','added_fp','removed_fp','gained_tumor','lost_tumor')}
            details[mode]=dict(changed_seed_layer_count=len(c),changed_seeds=len(set((q['case'],q['side'],q['seed_fraction']) for q in c)),**changes)
        methods={name:pooled(x) for name,x in groups.items()}
        by_method={}
        for name,vals in groups.items():
            by_method[name]={}
            for metric in ('missed_superior_mm','extra_superior_mm','missed_inferior_mm','extra_inferior_mm','fp','fn'):
                m=max(float(v[metric]) for v in vals if v[metric]!='')
                by_method[name][metric]=dict(maximum=m,origins=[keys(v) for v in vals if v[metric]!='' and float(v[metric])==m])
        opts_summary=dict(count=len(opts),contained_gt=sum(int(q['added_tp'])>0 for q in opts),outside_gt_extent=sum(q['outside_any_reference_plane']=='True' for q in opts),
                          tp=sum(int(q['added_tp']) for q in opts),fp=sum(int(q['added_fp']) for q in opts))
        output[k]=dict(patients=len(subset),seeds=len(branches),default_branch_active=sum(bool(v['branch_default']) for v in branches),
                       optional_branch_active=sum(bool(v['branch_optional']) for v in branches),localized_evaluation_invoked=sum(int(v['branch_probe_count'])>0 for v in branches),
                       mode_vs_its_previous=details,optional_all_vs_default=opts_summary,methods=methods,worst=by_method,
                       candidate_pairings={a+"_vs_"+h:paired(groups[a],groups[h]) for a,h in (('candidate_default','baseline_default'),('candidate_all_optional','baseline_all_optional'),('candidate_default','local'),('candidate_default','native_kidney_cyst'),('candidate_all_optional','candidate_default'))})
    with (r/'renal_cold_paired_receipt.json').open('x') as f:json.dump(dict(unit="One case, side, seed origin per observation. Three origins per side are paired sensitivity analyses and not independent patients. Native LPS slice indices in change and overlay CSVs are 1-based. Dice excludes the hand-drawn seed unless prefixed full_.",scopes=output),f,indent=2)
if __name__=='__main__':main(Path(sys.argv[1]))
