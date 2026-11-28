"""Independent four-way assessment of superior renal poles after the prespecified release."""
import argparse
import csv
import hashlib
import json
from pathlib import Path

import nibabel as nib
import numpy as np
from scipy import ndimage

from experiments.real_reference_validation.holdout.audit_kidney import read
from experiments.results.real_reference_poles_deep_20261128.holdout.score_c3_deep import load_verified


def digest(path):
    h=hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda:f.read(1048576),b""):
            h.update(block)
    return h.hexdigest()


def counts_for(pred,semantic,side_slice,other_slice,model_class=None):
    values=[]
    for z in range(len(pred)):
        if isinstance(model_class, tuple):
            p=(pred[z]==model_class[0]) | (pred[z]==model_class[1])
        else:
            p=(pred[z]==model_class) if model_class is not None else (pred[z]!=0)
        truth=semantic[z,:,side_slice]!=0
        n=int(truth.sum())
        pp=int(p.sum())
        tp=int(np.count_nonzero(truth & p[:,side_slice]))
        opp=int(np.count_nonzero(p[:,other_slice] & (semantic[z,:,other_slice]!=0)))
        values.append((n,pp,tp,opp))
    return np.asarray(values).T


def measured(counts,z,dz,has_other):
    gt,pred,hits,opp=counts
    gs,ps,ts=(np.flatnonzero(i) for i in (gt,pred,hits))
    subset=np.arange(len(gt))!=z
    tp=int(hits[subset].sum());fp=int(pred[subset].sum())-tp;fn=int(gt[subset].sum())-tp
    first,last=int(gs[0]),int(gs[-1])
    p0,p1=(int(ps[0]),int(ps[-1])) if ps.size else (None,None)
    t0,t1=(int(ts[0]),int(ts[-1])) if ts.size else (None,None)
    miss_hi=(last-t1)*dz if t1 is not None else None
    extra_hi=max(0,p1-last)*dz if p1 is not None else 0.
    upper = gs[-2:]
    endpoint = {}
    for key,planes in (("upper_two",upper),("uppermost",gs[-1:]),("penultimate",gs[-2:-1])):
        tt=int(hits[planes].sum())
        ff=int(pred[planes].sum())-tt
        nn=int(gt[planes].sum())-tt
        denom=2*tt+ff+nn
        endpoint.update({key+"_planes":len(planes),key+"_contains_seed":bool(z in planes),
                         key+"_reference_voxels":tt+nn,key+"_tp":tt,key+"_fp":ff,key+"_fn":nn,
                         key+"_dice":2*tt/denom if denom else None,
                         key+"_recall":tt/(tt+nn) if tt+nn else None})
    return dict(tp=tp,fp=fp,fn=fn,dice=2*tp/(2*tp+fp+fn),recall=tp/(tp+fn),
                precision=tp/(tp+fp) if tp+fp else None,reference_first=first+1,reference_last=last+1,
                prediction_first=p0+1 if p0 is not None else None,prediction_last=p1+1 if p1 is not None else None,
                first_hit=t0+1 if t0 is not None else None,last_hit=t1+1 if t1 is not None else None,
                missed_superior_mm=miss_hi,extra_superior_mm=extra_hi,
                signed_superior_extent_mm=(p1-last)*dz if p1 is not None else None,
                abs_superior_extent_mm=abs(p1-last)*dz if p1 is not None else None,
                joint_superior_error_mm=miss_hi+extra_hi if miss_hi is not None else None,
                missed_inferior_mm=(t0-first)*dz if t0 is not None else None,
                extra_inferior_mm=max(0,first-p0)*dz if p0 is not None else 0.,
                superior_extra_voxels=int(pred[last+1:].sum()),whole_extra_voxels=int(pred[gt==0].sum()),
                hit_slices=len(ts),reference_slices=len(gs),omitted_reference_slices=len(gs)-len(ts),
                opposite_kidney_voxels=int(opp.sum()) if has_other else None,**endpoint)


def seed_plane(truth,z,shape,side_slice):
    labels,_=ndimage.label(truth[z])
    counts=np.bincount(labels.ravel())[1:]
    assert len(counts)>0
    seed=np.zeros(shape,np.uint8)
    seed[z,:,side_slice]=(labels==counts.argmax()+1)*255
    return seed


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    for field in ("cache","previous_cap","candidate","freeze_receipt","output"):
        ap.add_argument(field,type=Path)
    args=ap.parse_args();root=args.cache
    freeze=json.loads(args.freeze_receipt.read_text())
    assert freeze["old_case_retest_complete"] and freeze["modality"]=="renal"
    old=load_verified(root/"old_renal_assisted.py","6ab7a83425cea7d0007ffbd8bb02bfaf90ea5ee17856026529c00f4ed8b0c1e7","previous_renal_locked")
    previously=load_verified(args.previous_cap,"f37fe91cdee0ed3614c62780fad213f3f7a812938836c3a3435614f71df555f7","disclosed_frozen_cap")
    new=load_verified(args.candidate,freeze["candidate_sha256"],"updated_renal_locked")
    pre=json.loads((root/"kidney_preflight.json").read_text())
    files={(r["case"],r["file"]):r["sha256"] for r in json.loads((root/"kits23/selection.json").read_text())}
    weights={s.split()[1]:s.split()[0] for s in Path("models/CHECKSUMS.sha256").read_text().splitlines() if s.strip() and not s.startswith("#")}
    rows=[];optional_rows=[];usage=[]
    for info in pre:
        case=info["case"];d=root/"kits23"/case;shape=tuple(info["shape"]);aff=np.asarray(info["affine"])
        for filename in ("imaging.nii.gz","segmentation.nii.gz"):
            assert digest(d/filename)==files[case,filename]
        with np.load(root/"model_cache"/(case+".npz"),allow_pickle=False) as cache:
            assert str(cache["case"])==case and str(cache["source_sha256"])==files[case,"imaging.nii.gz"]
            assert str(cache["graph_sha256"])==weights["models/organs.onnx"] and str(cache["weights_sha256"])==weights["models/organs.onnx.data"]
            assert str(cache["axes"])=="LPS" and not bool(cache["used_fallback"])
            np.testing.assert_array_equal(cache["affine"],aff);model=cache["labels"]
            assert model.shape==shape and model.dtype==np.uint8
        ct=read(d/"imaging.nii.gz",shape,nib.load(d/"imaging.nii.gz").dataobj.dtype)
        seg=read(d/"segmentation.nii.gz",shape,np.uint8)
        assert set(np.unique(seg))<={0,1,2,3} and np.isfinite(ct).all()
        for side in info["sides"]:
            split=info["split"]
            left,right=slice(split,None),slice(None,split)
            own,opp=(left,right) if side=="left" else (right,left)
            gt=seg[:,:,own]!=0
            occ=np.flatnonzero(gt.any(axis=(1,2)))
            classes=(3,23) if side=="left" else (2,24)
            native=counts_for(model,seg,own,opp,classes)
            parenchyma=counts_for(model,seg,own,opp,classes[0])
            for fraction in (.5,.25,.75):
                z=int(occ[round((len(occ)-1)*fraction)])
                seed=seed_plane(gt,z,shape,own)
                previous=old.propose_renal_with_reference(ct,seed,z,affine=aff,organ_labels=model)
                local=previous.local_mask if previous.used_model else previous.mask
                updated=new.propose_renal_with_reference(ct,seed,z,affine=aff,organ_labels=model)
                preceding=previously.propose_renal_with_reference(ct,seed,z,affine=aff,organ_labels=model)
                active=updated.mask.copy()
                seen=set();total_added=0;true_added=0;true_planes=0;outside_planes=0;nonoverlap_inside=0
                for k,plane in updated.optional_cap_planes:
                    assert isinstance(k,(int,np.integer)) and 0<=k<len(seed) and k!=z and k not in seen
                    assert plane.shape==seed[k].shape and plane.dtype==np.uint8 and set(np.unique(plane))<={0,255} and plane.any()
                    assert not active[k].any() and not seed[k].any()
                    seen.add(k);active[k]=plane
                    added=int(np.count_nonzero(plane));hit=int(np.count_nonzero((plane[:,own]!=0) & gt[k]));count=int(gt[k].sum())
                    total_added+=added;true_added+=hit;true_planes+=int(hit>0)
                    outside_planes+=int(count==0);nonoverlap_inside+=int(count>0 and hit==0)
                    optional_rows.append(dict(case=case,side=side,seed_fraction=fraction,seed_1based=z+1,
                        option_1based=int(k)+1,reference_first=int(occ[0])+1,reference_last=int(occ[-1])+1,
                        reference_pixels_on_source_plane=count,added_pixels=added,added_tp=hit,added_fp=added-hit,
                        source_seed_conflicts=0,other_option_or_default_conflicts=0,
                        beyond_superior_mm=max(0,int(k)-int(occ[-1]))*float(aff[2,2]),
                        below_inferior_mm=max(0,int(occ[0])-int(k))*float(aff[2,2]),
                        contralateral_gt_added=int(np.count_nonzero((plane[:,opp]!=0)&(seg[k,:,opp]!=0)))))
                assert np.count_nonzero(active!=updated.mask)==total_added
                usage.append(dict(case=case,side=side,seed_fraction=fraction,options=len(seen),
                    source_1based=','.join(str(int(i)+1) for i in sorted(seen)),
                    options_with_true_intersection=true_planes,options_outside_all_reference_layers=outside_planes,
                    options_inside_reference_extent_without_overlap=nonoverlap_inside,
                    added_tp=true_added,added_fp=total_added-true_added))
                for name,mask,prior in (("local",local,False),("native_model",None,True),("native_parenchyma",None,True),
                                        ("old_assisted",previous.mask,previous.used_model),
                                        ("previous_cap",preceding.mask,preceding.used_model),
                                        ("new_assisted",updated.mask,updated.used_model),("new_all_optional",active,updated.used_model)):
                    if mask is None:
                        count=parenchyma if name=="native_parenchyma" else native
                    else:
                        np.testing.assert_array_equal(mask[z],seed[z])
                        count=counts_for(mask,seg,own,opp)
                    rows.append(dict(case=case,side=side,seed_fraction=fraction,seed_1based=z+1,
                                     seed_voxels=int(np.count_nonzero(seed[z])),spacing_z_mm=float(aff[2,2]),method=name,
                                     used_model=bool(prior),**measured(count,z,float(aff[2,2]),len(info["sides"])==2)))
                del seed,previous,preceding,updated,local,active
                print(case,side,fraction,flush=True)
        del seg,model,ct
    with args.output.open("x",newline="") as f:
        writer=csv.DictWriter(f,rows[0]);writer.writeheader();writer.writerows(rows)
    for name,items,empty_fields in (("optional_layer_evidence.csv",optional_rows,("case","side","seed_fraction","seed_1based","option_1based","reference_first","reference_last","reference_pixels_on_source_plane","added_pixels","added_tp","added_fp","source_seed_conflicts","other_option_or_default_conflicts","beyond_superior_mm","below_inferior_mm","contralateral_gt_added")),("optional_per_seed.csv",usage,())):
        with (args.output.parent/name).open("x",newline="") as f:
            w=csv.DictWriter(f,items[0] if items else empty_fields);w.writeheader();w.writerows(items)


if __name__=="__main__":
    main()
