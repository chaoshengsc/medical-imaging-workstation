"""Check official component-level tumor delineations on the exact two prespecified source slices."""
from pathlib import Path
from collections import defaultdict
import re,json,csv,hashlib,sys
import numpy as np
from select_upper_mass import member
from experiments.real_reference_validation.holdout.audit_kidney import geometry,native_columns
def native_two(path,index,shape):
    planes=np.empty((2,*shape[1:]),np.uint8)
    for col,s in enumerate(native_columns(path,shape)):
        planes[:,:,col]=s[index,:]
    return planes
def main(p,r):
    sources=json.loads((r/'renal_target_native_geometry.json').read_text());tree=json.loads((p/'source_git_tree.json').read_text())['tree'];rows=[];files=[]
    for g in sources:
        case=g['case'];f=p/'kits23'/case/'segmentation.nii.gz'
        shape,aff=geometry(f);split=next(k['split'] for k in json.loads((p/'kidney_preflight.json').read_text()) if k['case']==case)
        inst=defaultdict(dict)
        for v in tree:
            pat=re.fullmatch(r'dataset/'+case+r'/instances/tumor_instance-(\d+)_annotation-(\d+)\.nii\.gz',v['path'])
            if not pat:continue
            name,annotation=map(int,pat.groups());src=member(v,p);sh,af=geometry(src)
            assert sh==shape;np.testing.assert_allclose(af,aff,rtol=0,atol=1e-5)
            inst[name][annotation]=src
            files.append(dict(case=case,file=src.name,git_blob=v['sha'],sha256=hashlib.sha256(src.read_bytes()).hexdigest()))
        assert len(inst)>=1 and all(set(ann)=={1,2,3} for ann in inst.values())
        for s in g['sides']:
            if not s['eligible']:continue
            z=np.array(s['reference_1based_z'])-1;own=slice(None,split) if s['side']=='right' else slice(split,None)
            gt=native_two(f,z,shape)[:,:,own]==2
            every=np.zeros_like(gt);any_=np.zeros_like(gt);majority=np.zeros_like(gt)
            for group in inst.values():
                votes=np.zeros(gt.shape,np.uint8)
                for img in group.values():
                    raw=native_two(img,z,shape)[:,:,own];assert np.isin(raw,[0,1]).all();votes+=raw
                every |= votes==3;any_ |= votes>=1;majority |= votes>=2
            for i,src_z in enumerate(z):
                rows.append(dict(case=case,side=s['side'],source_1based=int(src_z)+1,distinct_tumor_instances=len(inst),distinct_public_delineations_per_instance=3,reference_semantic_tumor=int(gt[i].sum()),unanimous_voxels=int(every[i].sum()),majority_voxels=int(majority[i].sum()),any_voxels=int(any_[i].sum()),disagreement_voxels=int((any_[i]&~every[i]).sum()),released_semantic_xor_majority=int(np.count_nonzero(majority[i]^gt[i]))))
    (r/'tumor_instance_src.json').open('x').write(json.dumps(files,indent=2))
    with (r/'tumor_instance_agreement.csv').open('x',newline='') as f:
        w=csv.DictWriter(f,rows[0]);w.writeheader();w.writerows(rows)
if __name__=='__main__':main(*map(Path,sys.argv[1:]))
