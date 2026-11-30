"""Screen the registered KiTS23 upper-pole mass criterion using only official manual segmentation."""
from pathlib import Path
import csv,gzip,hashlib,json,subprocess,sys
from collections import defaultdict
import numpy as np
from experiments.real_reference_validation.holdout.audit_kidney import geometry,native_columns
REV="c1088353084c17b8882a11db71429e7c022b7785"
def fetch(url,dest,max_size):
    if dest.is_file():return
    dest.parent.mkdir(parents=True,exist_ok=True)
    tmp=dest.with_suffix(dest.suffix+'.partial')
    subprocess.run(["curl","-fsSL","--retry","4","--retry-all-errors","--max-time","130","--max-filesize",str(max_size),"-o",str(tmp),url],check=True);tmp.replace(dest)
def member(item,cache):
    path=item['path'];d=cache/'label_screen'/path;u='https://raw.githubusercontent.com/neheller/kits23/'+REV+'/'+path;fetch(u,d,item['size']+1)
    raw=d.read_bytes();assert len(raw)==item['size'] and hashlib.sha1(f'blob {len(raw)}\0'.encode()+raw).hexdigest()==item['sha']
    return d
def profile(file):
    shape,aff=geometry(file);assert aff[0,0]>0 and aff[1,1]>0 and aff[2,2]>0
    counts=np.zeros((shape[0],shape[2]),np.int64);tumor=np.zeros_like(counts)
    for x,plane in enumerate(native_columns(file,shape)):
        assert int(plane.max())<=3
        counts[:,x]=np.count_nonzero(plane,axis=1)
        tumor[:,x]=np.count_nonzero(plane==2,axis=1)
    return counts,tumor,shape,aff
def sides_from_instances(entries,cache,counts):
    groups=defaultdict(list)
    for ent in entries:
        f=member(ent,cache);sh,af=geometry(f);xz=[]
        for x,plane in enumerate(native_columns(f,sh)):
            if plane.any():xz.append(x)
        assert xz
        groups[f.name.split('_')[1]].append((min(xz),max(xz)))
    assert groups and all(len(g)==3 for g in groups.values())
    bounds=sorted((min(a for a,b in g),max(b for a,b in g)) for g in groups.values())
    if len(bounds)==1:
        x0,x1=bounds[0];side='left' if (x0+x1)/2>(counts.shape[1]-1)/2 else 'right'
        return [(side,slice(None))],None,"single verified reader instance"
    if bounds[0][1]<bounds[1][0]:
        gap=[k for k in range(bounds[0][1]+1,bounds[1][0]) if not counts[:,k].any()]
        if gap:
            split=gap[len(gap)//2];return [('right',slice(None,split)),('left',slice(split,None))],split,'reader-confirmed empty sagittal plane'
    raise ValueError('cannot separate with simple plane; require physical component assignment')
def main(p,r):
    tr=p/'source_git_tree.json';fetch('https://api.github.com/repos/neheller/kits23/git/trees/'+REV+'?recursive=1',tr,20000000)
    tree=json.loads(tr.read_text());assert not tree['truncated'];filemap={x['path']:x for x in tree['tree'] if x['type']=='blob'}
    selected=[];rows=[]
    ck=p/'renal_screen_progress.json'
    if ck.exists():rows=json.loads(ck.read_text());selected=[x['case'] for x in rows if x['accepted']]
    for idx in range(100+len(rows),140):
        if len(selected)>=2:break
        case=f'case_{idx:05d}';base=f'dataset/{case}/';key=base+'segmentation.nii.gz'
        assert key in filemap,case
        ent=filemap[key];f=member(ent,p)
        c,t,shape,aff=profile(f);xpop=c.sum(axis=0);nz=np.flatnonzero(xpop)
        cuts=[]
        for j in np.flatnonzero(np.diff(nz)>1):
            k=int((nz[j+1]+nz[j])//2);ratio=xpop[:k].sum()/xpop.sum()
            if .10<ratio<.90:cuts.append(k)
        if len(cuts)==1:
            split=cuts[0];sides=[('right',slice(None,split)),('left',slice(split,None))];basis='whole-kidney bilateral empty sagittal plane'
        else:
            instances=[x for k,x in filemap.items() if k.startswith(base+'instances/kidney_instance-') and k.endswith('.nii.gz')]
            sides,split,basis=sides_from_instances(instances,p,c)
        spacing=np.diag(aff)[:3];plane_area=spacing[0]*spacing[1];ls=[]
        for side,sl in sides:
            gt=c[:,sl].sum(axis=1);tum=t[:,sl].sum(axis=1);zz=np.flatnonzero(gt);high=zz[-2:]
            assert len(high)==2
            tv=int(tum[high].sum());n=int(gt[high].sum());area=float(plane_area*tv);frac=tv/n;eligible=side=="right" and area>=500 and frac>=.80
            tx=np.flatnonzero(tum)
            ls.append(dict(side=side,eligible=eligible,top2_sources_1based=[int(k)+1 for k in high],top2_gt_voxels=[int(gt[k]) for k in high],top2_tumor_voxels=[int(tum[k]) for k in high],top2_tumor_area_mm2_sum=area,top2_tumor_fraction=frac,tumor_tip_to_kidney_tip_mm=float((high[-1]-tx[-1])*spacing[2]) if len(tx) else None))
        record=dict(case=case,accepted=any(x['eligible'] for x in ls),official_git_blob_sha1=ent['sha'],label_sha256=hashlib.sha256(f.read_bytes()).hexdigest(),native_shape=shape,spacing_xyz_mm=spacing.tolist(),split_x=split,side_assignment=basis,sides=ls,reason='qualifying right renal tip tumor' if any(x['eligible'] for x in ls) else 'right kidney did not meet both prespecified criteria')
        if record['accepted']:selected.append(case)
        rows.append(record);ck.write_text(json.dumps(rows,indent=2));print(case,record['accepted'],len(selected),flush=True)
    assert len(selected)<=2 and (len(selected)==2 or rows[-1]["case"]=="case_00139")
    with (r/'renal_label_selection.json').open('x') as h:json.dump(dict(eligible_patients=selected,screened=rows,selection_used_ct=False,selection_used_any_model=False),h,indent=2)
    out=[]
    for row in rows:
        for d in row['sides']:
            out.append(dict(case=row['case'],patient_selected=row['accepted'],source_spacing_z_mm=row['spacing_xyz_mm'][2],cohort_reason=row['reason'],**d))
    with (r/'renal_eligibility.csv').open('x',newline='') as h:
        w=csv.DictWriter(h,out[0]);w.writeheader();w.writerows(out)
if __name__=='__main__':main(*map(Path,sys.argv[1:]))
