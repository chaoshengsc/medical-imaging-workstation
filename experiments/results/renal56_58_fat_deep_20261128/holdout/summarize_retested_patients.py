"""Read immutable old scores and every changed voxel to report the complete per-patient retest."""
import csv,json,sys
from pathlib import Path
from collections import defaultdict

def read(p):
    with p.open() as f:return list(csv.DictReader(f))
def key(row):
    return row['case'],row['side'],row['seed_fraction']
def write(p,rows):
    with p.open("x",newline="") as f:
        w=csv.DictWriter(f,rows[0]);w.writeheader();w.writerows(rows)

def main(d):
    old=read(d/'renal_baseline.csv');new=read(d/'renal_candidate.csv');change=read(d/'renal_changed_voxels.csv')
    sig={(key(v),v['method'].replace('baseline_','')):v for v in old if v['method'].startswith('baseline_')}
    cases={v['case'] for v in new};locked=json.loads((d/'renal_label_selection.json').read_text());assert cases==set(locked['eligible_patients'])
    deltas=defaultdict(list)
    for v in change:deltas[(key(v),v['mode'])].append(v)
    rows=[];patient_center=[]
    for n in new:
        mode=n['method'].replace('candidate_','');sample=key(n);idx=(sample,mode);b=sig[idx]
        assert int(n['seed_1based'])==int(b['seed_1based'])
        y=dict(case=n['case'],side=n['side'],affected=n['target_side'],mode=mode,origin_percent=float(n['seed_fraction'])*100,seed_source1=int(n['seed_1based']))
        metric_ids=['last_two_tumor_ref','last_two_tumor_tp','last_two_tumor_fn','tip_tumor_tp','tip_tumor_fn','upper_two_fp','upper_two_tp','upper_two_fn','upper_two_dice','missed_superior_mm','extra_superior_mm','missed_inferior_mm','extra_inferior_mm','superior_extra_voxels','opposite_kidney_voxels','full_fp','full_tp','full_fn','dice','tumor_nonseed_tp','tumor_nonseed_fn','parenchyma_nonseed_tp','parenchyma_nonseed_fn']
        for k in metric_ids:
            y["old_"+k]=b[k];y["new_"+k]=n[k]
        edits=deltas[idx]
        y['changed_layers']=len(edits)
        y['changed_sources_1based']=" ".join(str(v['source_1based']) for v in edits)
        for k in ('gained_tp','lost_tp','added_fp','removed_fp','tumor_gained_tp','tumor_lost_tp','parenchyma_gained_tp','parenchyma_lost_tp','cyst_gained_tp','cyst_lost_tp'):
            y['whole_'+k]=sum(int(v[k]) for v in edits)
        assert int(n['full_tp'])-int(b['full_tp'])==y['whole_gained_tp']-y['whole_lost_tp']
        assert int(n['full_fp'])-int(b['full_fp'])==y['whole_added_fp']-y['whole_removed_fp']
        for tissue in ('tumor','parenchyma','cyst'):
            assert int(n[tissue+'_nonseed_tp'])-int(b[tissue+'_nonseed_tp'])==y['whole_'+tissue+'_gained_tp']-y['whole_'+tissue+'_lost_tp']
        rows.append(y)
        if n['target_side']=='True' and float(n['seed_fraction'])==.5:patient_center.append(y)
    assert len(rows)==sum(len(v['sides']) for v in locked['screened'] if v['accepted'])*3*2
    assert len(patient_center)==sum(sum(x['eligible'] for x in v['sides']) for v in locked['screened'] if v['accepted'])*2
    write(d/'retest_each_origin_paired.csv',rows);write(d/'retest_affected_patient_midpoint.csv',patient_center)

if __name__=='__main__':main(Path(sys.argv[1]))
