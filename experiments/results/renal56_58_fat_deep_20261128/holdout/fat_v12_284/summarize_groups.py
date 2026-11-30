"""Combine only patient-level fixed comparisons with separate prospective denominators."""
import csv,json,hashlib,sys
from pathlib import Path
def csvrows(p):
    with p.open() as f:return list(csv.DictReader(f))
def main(r):
    keys=("reference","old_tp","new_tp","old_fp","new_fp","old_fn","new_fn","fp_removed","fp_added","gt_lost","gt_recovered")
    specs=[('first_five',r/'first_five'),('second_five',r/'second_five')];by_patient={};joined={}
    for name,d in specs:
        previous=json.loads((d/'fat_release.json').read_text())['labels']['baseline']
        assert len(json.loads((d/'fat_native_cold_receipt.json').read_text())['patients'])==5
        for row in csvrows(d/'fat_cold_paired.csv'):
            n=int(row['public_subject'])
            for mode,contrast in [('soft','soft_vs_'+previous+'soft'),('default','default_vs_'+previous+'default')]:
                if row['contrast']==contrast:by_patient.setdefault(n,dict(cohort=name,metrics={})).setdefault('metrics',{}).setdefault(mode,{})[row['region']]={k:int(row[k]) for k in keys}
        for fname,index,seg in [('fat_depth5mm_cold.csv','region','depth_'),('fat_hu_frozen.csv','hu','hu_')]:
            for row in csvrows(d/fname):
                n=int(row['public_subject']);scope=(row['region']+'_' if index=='hu' else '')+row[index]
                by_patient[n]['metrics'][row['mode']][seg+scope]={k:int(row[k]) for k in keys}
        for row in csvrows(d/'fat_cold_paired_deep_distance.csv'):
            n=int(row['public_subject']);mode={'soft_vs_'+previous+'soft':'soft','default_vs_'+previous+'default':'default'}.get(row['contrast'])
            if mode:by_patient[n]['metrics'][mode]['deep_to_gt_'+row['deep_distance_to_manual']]={k:int(row[k]) for k in keys}
    assert len(by_patient)==10
    for name in ['first_five','second_five','joint_ten']:
        group={k:v for k,v in by_patient.items() if name=='joint_ten' or v['cohort']==name};scopes={}
        for mode in ('soft','default'):
            scopes[mode]={}
            for stratum in next(iter(group.values()))['metrics'][mode]:
                per=[row['metrics'][mode][stratum] for row in group.values()]
                z={k:sum(x[k] for x in per) for k in keys}
                delta=[x['old_fp']-x['new_fp'] for x in per]
                z.update(subjects_with_less_fp=sum(x>0 for x in delta),subjects_with_more_fp=sum(x<0 for x in delta),unchanged_fp=sum(x==0 for x in delta),patients_with_lost_gt=sum(x['gt_lost']>0 for x in per),patients_with_recovered_gt=sum(x['gt_recovered']>0 for x in per))
                scopes[mode][stratum]=z
        joined[name]=dict(patients=sorted(group),n=len(group),metrics=scopes)
    with (r/'fat_joint_ten_receipt.json').open('x') as f:json.dump(dict(cohorts=joined,by_patient=by_patient),f,indent=2)
    rows=[]
    for n,v in sorted(by_patient.items()):
        m=v['metrics']['soft'];row=dict(cohort=v['cohort'],subject=n)
        for a,b in [('all','full'),('deep','deep'),('depth_deep_ge5mm_external','deep5'),('deep_to_gt_over_3mm','far_from_gt')]:
            for k in ('old_fp','new_fp','old_fn','new_fn','fp_removed','fp_added','gt_lost','gt_recovered'):row[b+'_'+k]=m[a][k]
        for band in ('in_range','above_range','below_range','invalid_or_stored_padding'):
            for k in ('old_fn','new_fn','gt_lost','gt_recovered'):row['whole_'+band+'_'+k]=m['hu_whole_'+band][k]
        rows.append(row)
    with (r/'fat_joined_patient_table.csv').open('x',newline='') as f:
        w=csv.DictWriter(f,rows[0]);w.writeheader();w.writerows(rows)
if __name__=='__main__':main(Path(sys.argv[1]))
