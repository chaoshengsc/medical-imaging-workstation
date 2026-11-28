"""Diagnostic on already disclosed poles. Inputs limited to the four predefined kidneys."""
import argparse
import csv
import json
from pathlib import Path
import nibabel as nib
import numpy as np
from scipy import ndimage
from score_c3_deep import load_verified
from score_renal_poles import counts_for, measured, seed_plane
from experiments.real_reference_validation.holdout.audit_kidney import read


def area_ratio(a,b):
    return float(a/b) if b else None


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    for name in ("old_cache","second_cache","results"):
        ap.add_argument(name,type=Path)
    a=ap.parse_args();p=a.old_cache;r=a.results
    old=load_verified(p/"old_renal_assisted.py","6ab7a83425cea7d0007ffbd8bb02bfaf90ea5ee17856026529c00f4ed8b0c1e7","previous_disclosed")
    version=load_verified(p/"frozen_candidates/renal_final.py","f37fe91cdee0ed3614c62780fad213f3f7a812938836c3a3435614f71df555f7","disclosed_cap")
    verified={(v["case"],v["side"],float(v["seed_fraction"])):v for v in csv.DictReader((r/"pooled_kidney/renal_all_paired.csv").open()) if v["method"]=="new_assisted"}
    cases=[(a.old_cache,"case_00018",["left","right"]),(a.second_cache,"case_00019",["left"]),(a.second_cache,"case_00020",["right"])]
    out=[]
    for folder,case,sides in cases:
        d=folder/"kits23"/case
        pre=next(x for x in json.loads((folder/"kidney_preflight.json").read_text()) if x["case"]==case)
        shape=tuple(pre["shape"]);aff=np.asarray(pre["affine"])
        ct=read(d/"imaging.nii.gz",shape,nib.load(d/"imaging.nii.gz").dataobj.dtype)
        seg=read(d/"segmentation.nii.gz",shape,np.uint8)
        with np.load(folder/"model_cache"/(case+".npz"),allow_pickle=False) as archive:
            model=archive["labels"]
            assert str(archive["case"])==case and not bool(archive["used_fallback"])
            np.testing.assert_array_equal(archive["affine"],aff)
        left,right=slice(pre["split"],None),slice(None,pre["split"])
        for side in sides:
            classes=(3,23) if side=="left" else (2,24)
            own,opp=(left,right) if side=="left" else (right,left)
            gt=seg[:,:,own]!=0;occ=np.flatnonzero(gt.any(axis=(1,2)));end=int(occ[-1])
            for f in (.5,.25,.75):
                z=int(occ[round((len(occ)-1)*f)]);seed=seed_plane(gt,z,shape,own)
                earlier=old.propose_renal_with_reference(ct,seed,z,affine=aff,organ_labels=model)
                local=earlier.local_mask if earlier.used_model else earlier.mask
                after,evidence=version.fuse_renal_arrays(seed,local,z,model,aff,volume=ct)
                metrics=measured(counts_for(after,seg,own,opp),z,float(aff[2,2]),True)
                published=verified[case,side,f]
                assert all(int(published[k])==metrics[k] for k in ["tp","fp","fn","uppermost_tp","superior_extra_voxels"])
                olda=earlier.mask;last=int(np.flatnonzero(after.any(axis=(1,2)))[-1]);lastold=int(np.flatnonzero(olda.any(axis=(1,2)))[-1])
                area=after.sum(axis=(1,2),dtype=np.int64)//255
                for k in range(max(1,min(end,lastold)-3),min(len(after),max(end,last)+3)):
                    pre_mask=olda[k]!=0;mask=after[k]!=0;loc=local[k]!=0;organ=np.isin(model[k],classes)
                    truth_area=int(gt[k].sum());n=int(mask.sum());yt,xt=np.nonzero(mask)
                    if n:
                        groups,num=ndimage.label(mask);largest=int(np.bincount(groups.ravel())[1:].max())
                    else:num,largest=0,0
                    curr=float(area[k]);prior=float(area[k-1])
                    out.append(dict(case=case,side=side,seed_fraction=f,seed_1based=z+1,
                         superior_GT_1based=end+1,old_end_1based=lastold+1,new_end_1based=last+1,
                         plane_1based=k+1,offset_from_GT_plane=k-end,spacing_z_mm=aff[2,2],
                         area_per_pixel_mm2=aff[0,0]*aff[1,1],gt_px=truth_area,old_px=int(pre_mask.sum()),new_px=n,
                         ratio_new_vs_preceding_plane=area_ratio(curr,prior),ratio_gt_vs_preceding_plane=area_ratio(truth_area,int(gt[k-1].sum())),
                         local_px=int(loc.sum()),local_overlap_px=int(np.count_nonzero(mask & loc)),model_px=int(organ.sum()),
                         model_overlap_px=int(np.count_nonzero(mask & organ)),gt_overlap_px=int(np.count_nonzero(mask[:,own] & gt[k])),
                         new_components=num,largest_new_component_px=largest,new_centroid_y=float(yt.mean()) if n else None,
                         new_centroid_x=float(xt.mean()) if n else None,new_median_hu=float(np.median(ct[k][mask])) if n else None,
                         extended_by_cap=k in evidence.get("ct_extended_caps_z0",()),restored_by_local=k in evidence.get("ct_restored_local_z0",())))
    with (r/"disclosed_cap_plane_diagnostics.csv").open("x",newline="") as h:
        w=csv.DictWriter(h,out[0]);w.writeheader();w.writerows(out)


if __name__=="__main__":
    main()
