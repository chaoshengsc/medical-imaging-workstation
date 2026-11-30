"""Aggregate paired changes for the prespecified tumor side; retain controls and denominators."""
from pathlib import Path
import csv,json,sys
from statistics import mean
from summarize_renal import paired,pooled
def read(p):
    with p.open() as f:return list(csv.DictReader(f))
def key(x):return x['case'],x['side'],x['seed_fraction']
def status(before,after,increasing=True):
    both=[(float(before[k]),float(v)) for k,v in after.items() if v not in ('',None) and before[k] not in ('',None)]
    signed=[(b-a)*(1 if increasing else -1) for a,b in both]
    return dict(win=sum(x>1e-12 for x in signed),loss=sum(x<-1e-12 for x in signed),tie=sum(abs(x)<=1e-12 for x in signed),mean_delta=(mean([b-a for a,b in both]) if both else None))
def main(r):
    ds=read(r/'renal_baseline.csv')+read(r/'renal_candidate.csv');changes=read(r/'renal_changed_voxels.csv')
    masks={key(v):v['cohort_stratum'] for v in ds}
    scopes={'all':ds,'target':[v for v in ds if v['target_side']=='True'],'contralateral':[v for v in ds if v['target_side']=='False']}
    for case in sorted({v['case'] for v in ds}):
        for condition in ('upper_pole_tumor','contralateral_control'):
            scopes[case+'_'+condition]=[v for v in ds if v['case']==case and v['cohort_stratum']==condition]
    out={};flat=[]
    for group,rows in scopes.items():
        models={m:{key(v):v for v in rows if v['method']==m} for m in {v['method'] for v in rows}}
        subset=set(models['candidate_default']);patients=sorted({k[0] for k in subset})
        details={}
        for m,records in models.items():
            d=pooled(list(records.values()))
            extra={k:sum(int(x[k]) for x in records.values()) for k in ('tip_tumor_ref','tip_tumor_tp','tip_tumor_fn','tip_outside_target_kidney_fp','penult_tumor_ref','penult_tumor_tp','penult_tumor_fn','last_two_tumor_ref','last_two_tumor_tp','last_two_tumor_fn','last_two_outside_target_kidney_fp')}
            for label in ('tip','penult','last_two'):
                tp,ref=extra[label+'_tumor_tp'],extra[label+'_tumor_ref']
                extra[label+'_pooled_tumor_recall']=tp/ref if ref else None
            details[m]=dict(d,**extra)
            flat.append(dict(scope=group,method=m,patients=len(patients),origins=len(records),whole_nonseed_dice=d['dice'],whole_upper_two_dice=d['upper_two_dice'],whole_uppermost_dice=d['uppermost_dice'],whole_upper_two_tp=d['sum_upper_two_tp'],whole_upper_two_fp=d['sum_upper_two_fp'],whole_upper_two_fn=d['sum_upper_two_fn'],upper_miss_mm_max=d['max_missed_superior_mm'],upper_over_mm_max=d['max_extra_superior_mm'],opposite_kidney_voxels=d['sum_opposite_kidney_voxels'],**extra))
        comparisons={};voxel={}
        for name,baseline,candidate in [('default_pair','baseline_default','candidate_default'),('explicit_all_pair','baseline_all_optional','candidate_all_optional'),('all_vs_default','candidate_default','candidate_all_optional'),('assisted_vs_local','local','candidate_default'),('assisted_vs_native','native_kidney_cyst','candidate_default')]:
            b,c=models[baseline],models[candidate];assert set(b)==set(c)
            g=paired(list(c.values()),list(b.values()))
            for metric,higher in [('tip_tumor_tp',True),('last_two_tumor_tp',True),('last_two_tumor_recall',True),('last_two_outside_target_kidney_fp',False)]:
                g[metric]=status({k:v[metric] for k,v in b.items()},{k:v[metric] for k,v in c.items()},higher)
            comparisons[name]=g
        for mode in ('default','all_optional'):
            chosen=[v for v in changes if key(v) in subset and v['mode']==mode]
            voxel[mode]={name:sum(int(v[name]) for v in chosen) for name in ('gained_tp','lost_tp','added_fp','removed_fp','gained_tumor','lost_tumor')}
            voxel[mode]['changed_origins']=len({key(v) for v in chosen})
        out[group]=dict(patients=patients,n_origins=len(subset),methods=details,paired=comparisons,voxel_changes=voxel)
    with (r/'renal_target_readout.csv').open('x',newline='') as f:
        w=csv.DictWriter(f,flat[0]);w.writeheader();w.writerows(flat)
    with (r/'renal_target_cold_receipt.json').open('x') as f:
        json.dump(dict(interpretation='The prediction is one whole-kidney binary object. Tumor TP/FN assess coverage of label 2; predicted normal renal or cyst pixels are correct organ coverage, not tumor false positives. FP is scored outside ipsilateral whole kidney. Tumor-only uppermost recall excludes cases without uppermost tumor; last-two contains tumor on every target organ. Multiple starting planes within one subject are correlated repeated measures.',scopes=out),f,indent=2)
if __name__=='__main__':main(Path(sys.argv[1]))
