"""Score the last reference slices and the next source slices of the original failure case."""
import argparse
import csv
import json
import sys
from pathlib import Path

import numpy as np
import nibabel as nib

from score_original_kidneys import scorer

def evaluate(candidate, sha):
    cohort, prior = scorer.paths(12,"case_00012")
    folder=cohort/"kits23"/"case_00012"
    manifest={e["file"]:e["sha256"] for e in json.loads((folder.parent/"selection.json").read_text()) if e["case"]=="case_00012"}
    for filename in ("imaging.nii.gz","segmentation.nii.gz"):
        assert scorer.digest(folder/filename)==manifest[filename]
    shape,aff=scorer.data.geometry(folder/"imaging.nii.gz")
    label_shape, label_aff=scorer.data.geometry(folder/"segmentation.nii.gz")
    assert shape==label_shape
    np.testing.assert_allclose(aff,label_aff,rtol=0,atol=1e-5)
    with np.load(prior,allow_pickle=False) as f:
        assert str(f["case"])=="case_00012" and str(f["source_sha256"])==manifest["imaging.nii.gz"] and not bool(f["used_fallback"])
        np.testing.assert_allclose(aff,f["affine"],atol=1e-5,rtol=0)
        model=f["labels"]
    ct=scorer.data.read(folder/"imaging.nii.gz",shape,nib.load(folder/"imaging.nii.gz").dataobj.dtype)
    gt=scorer.data.read(folder/"segmentation.nii.gz",shape,np.uint8)
    entry=next(r for r in json.loads((cohort/"kidney_preflight.json").read_text()) if r["case"]=="case_00012")
    own=slice(entry["split"],None);sem=gt[:,:,own];truth=sem!=0
    occupied=np.flatnonzero(truth.any(axis=(1,2)))
    mod=scorer.load_verified(candidate,sha,"candidate_detailed")
    results=[];details=[]
    for fraction in (.5,.25,.75):
        z=int(occupied[round((len(occupied)-1)*fraction)])
        seed=scorer.seed_plane(truth,z,shape,own)
        opt=[]
        if hasattr(mod,"baseline") and hasattr(mod,"fuse_renal_arrays"):
            local=mod.baseline.track_renal_seed(ct,seed,z,affine=aff)
            mask,e=mod.fuse_renal_arrays(seed,local,z,model,aff,volume=ct,optional_cap_planes=opt)
            diag={k:v for k,v in e.items() if "branch" in k or k=="terminal_review"}
            details.append(dict(fraction=fraction,diagnostics=diag))
        else:
            result=mod.propose_renal_with_reference(ct,seed,z,affine=aff,organ_labels=model)
            mask=result.mask;opt=result.optional_cap_planes
        opts=dict(opt)
        for k in range(occupied[-1]-4,min(len(gt),occupied[-1]+5)):
            for mode in ("automatic","all_optional"):
                plane=(opts[k] if mode=="all_optional" and k in opts else mask[k])!=0
                n=int(plane.sum());hits=int((plane[:,own]&truth[k]).sum());ref=int(truth[k].sum())
                results.append(dict(seed_fraction=fraction,source_1based=int(k+1),source_sha=sha,mode=mode,
                    auto_voxels=int(np.count_nonzero(mask[k])),offered=k in opts,tp=hits,fp=n-hits,fn=ref-hits,
                    tumor_tp=int((plane[:,own]&(sem[k]==2)).sum()),tumor_reference=int((sem[k]==2).sum()),
                    dice=2*hits/(n+ref) if n+ref else None))
    return results,details

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("candidate",type=Path);p.add_argument("sha");p.add_argument("output",type=Path);a=p.parse_args()
    a.output.mkdir(exist_ok=True,parents=True)
    rows,details=evaluate(a.candidate,a.sha)
    with (a.output/"target_layers.csv").open("x",newline="") as f:
        w=csv.DictWriter(f,rows[0]);w.writeheader();w.writerows(rows)
    with (a.output/"diagnostics.json").open("x") as f:json.dump(details,f,indent=2,default=lambda x:x.item() if isinstance(x,np.generic) else x.tolist())
    print([(r["seed_fraction"],r["source_1based"],r["tp"],r["fp"]) for r in rows if r["mode"]=="all_optional" and 72<=r["source_1based"]<=75])
    print(str(details)[:1400])
