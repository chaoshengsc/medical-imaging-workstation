"""Collate per-patient spatial results and explicitly compare saved native masks of released versions."""
import argparse,csv,json
from pathlib import Path
import numpy as np
def rows(p):return list(csv.DictReader(p.open()))
def main(release,table,dest):
    rec=json.loads(release.read_text());ds=rows(table);far=rows(table.with_name(table.stem+'_deep_distance.csv'))
    contrast='soft_vs_'+rec['labels']['baseline']+'soft'
    public_ids=sorted({int(v['public_subject']) for v in ds});patient=[]
    keys=('reference','old_tp','new_tp','old_fp','new_fp','old_fn','new_fn','fp_removed','fp_added','gt_lost','gt_recovered')
    for i in public_ids:
        region={v['region']:v for v in ds if int(v['public_subject'])==i and v['contrast']==contrast}
        distance={v['deep_distance_to_manual']:v for v in far if int(v['public_subject'])==i and v['contrast']==contrast}
        masks={}
        for c in ('candidate','baseline'):
            with np.load(Path(rec['prediction_dirs'][c])/(str(i)+'.npz'),allow_pickle=False) as data:masks[c]={name:data[name] for name in ('default','soft')}
        difference={name:int(np.count_nonzero(masks['baseline'][name]!=masks['candidate'][name])) for name in ('default','soft')}
        assert difference['soft']==sum(int(region['all'][k]) for k in ('fp_removed','fp_added','gt_lost','gt_recovered'))
        dst={k:{name:int(v[name]) for name in keys} for k,v in region.items()}
        dst.update({'deep_manual_'+k:{name:int(v[name]) for name in keys} for k,v in distance.items()})
        patient.append(dict(public_id=i,changed_native_mask_voxels=difference,regions=dst))
    totals={area:{k:sum(row['regions'][area][k] for row in patient) for k in keys} for area in patient[0]['regions']}
    for area,summary in totals.items():
        delta=[v['regions'][area]['old_fp']-v['regions'][area]['new_fp'] for v in patient]
        summary['lower_fp_patient_counts']=dict(better=sum(x>0 for x in delta),worse=sum(x<0 for x in delta),same=sum(x==0 for x in delta))
    global_default_same=all(row['changed_native_mask_voxels']['default']==0 for row in patient)
    with dest.open('x') as f:json.dump(dict(previous=rec['labels']['baseline'],new=rec['labels']['candidate'],number_of_unique_patients=len(patient),native_default_bit_identical=global_default_same,patients=patient,total=totals),f,indent=2)
if __name__=='__main__':
    import sys
    main(*map(Path,sys.argv[1:]))
