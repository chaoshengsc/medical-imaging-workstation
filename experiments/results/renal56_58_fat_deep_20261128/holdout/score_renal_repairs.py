"""Score a single frozen renal production package per fresh process and per locked cohort."""
import argparse
import csv
import json
from pathlib import Path
import sys

import nibabel as nib
import numpy as np
from frozen_import import sha256
from frozen_repair_import import load_renal, observe_evidence
from renal_voxel_changes import diff_method
from tumor_cap_counts import tumor_cap


def table(path,rows,empty_header=()):
    with path.open("x",newline="") as f:
        writer=csv.DictWriter(f,rows[0] if rows else empty_header)
        writer.writeheader()
        writer.writerows(rows)


def apply_options(result,seed,manual,sideslice,opposite,semantic,occ):
    active=result.mask.copy()
    records=[]
    for k,plane in result.optional_cap_planes:
        assert isinstance(k,(int,np.integer)) and 0<=k<len(active) and k!=manual
        assert active[k].shape==plane.shape and plane.dtype==np.uint8 and not active[k].any() and not seed[k].any()
        assert set(np.unique(plane))=={0,255}
        active[k]=plane
        pred=plane[:,sideslice]!=0
        gt=semantic[k,:,sideslice]
        hits=int(np.count_nonzero(pred & (gt!=0)))
        records.append(dict(source_1based=int(k)+1,relative_to_last_ref=int(k)-int(occ[-1]),
                added_tp=hits,added_fp=int(np.count_nonzero(plane))-hits,added_tumor_tp=int(np.count_nonzero(pred & (gt==2))),
                added_cyst_tp=int(np.count_nonzero(pred & (gt==3))),outside_any_reference_plane=not bool(gt.any()),
                contralateral_intersection=int(np.count_nonzero((plane[:,opposite]!=0)&(semantic[k,:,opposite]!=0)))))
    return active,records


def components(semantic,own,affine):
    classes={}
    for tissue in (1,2,3):
        fields=[]
        for z,plane in enumerate(semantic):
            coords=np.nonzero(plane[:,own]==tissue)
            if len(coords[0]):fields.append((z,coords))
        classes[tissue]=fields
    vol=float(abs(np.linalg.det(affine[:3,:3])))/1000
    metadata={str(k):round(sum(len(ids[0]) for _,ids in fields)*vol,6) for k,fields in classes.items()}
    return classes,metadata


def tissue_scores(mask,labels,classes,own,manual):
    out={}
    for tissue,label in ((1,"parenchyma"),(2,"tumor"),(3,"cyst")):
        ref=tp=seed_tp=seed_ref=0
        for k,ids in classes[tissue]:
            n=len(ids[0])
            selected=mask[k,:,own][ids]
            hits=int(np.isin(selected,labels).sum()) if labels is not None else int(np.count_nonzero(selected))
            if k==manual:
                seed_tp,seed_ref=hits,n
            ref+=n;tp+=hits
        out.update({label+"_ref":ref,label+"_tp":tp,label+"_fn":ref-tp,
                    label+"_nonseed_ref":ref-seed_ref,label+"_nonseed_tp":tp-seed_tp,
                    label+"_nonseed_fn":(ref-seed_ref)-(tp-seed_tp),
                    label+"_nonseed_recall":(tp-seed_tp)/(ref-seed_ref) if ref>seed_ref else None})
    return out


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    for field in ("cache","package","release_json","output_directory"):
        ap.add_argument(field,type=Path)
    ap.add_argument("variant",choices=["baseline","candidate"])
    a=ap.parse_args()
    freeze=json.loads(a.release_json.read_text())
    assert freeze["old_case_retest_complete"] and freeze["modality"]=="renal"
    algorithm=load_renal(a.package,freeze["packages"][a.variant])
    evidence=observe_evidence(algorithm)
    sys.path.insert(0,str(Path(__file__).resolve().parents[2]/"real_reference_poles_deep_20261128"/"holdout"))
    from score_renal_poles import counts_for, measured, seed_plane
    from experiments.real_reference_validation.holdout.audit_kidney import read
    g=json.loads((a.cache/"kidney_preflight.json").read_text())
    sources={(v["case"],v["file"]):v["sha256"] for v in json.loads((a.cache/"kits23/selection.json").read_text())}
    expected_weights={s.split()[1]:s.split()[0] for s in Path("models/CHECKSUMS.sha256").read_text().splitlines()
                    if s.strip() and not s.startswith("#")}
    locking=json.loads((a.output_directory/"renal_label_selection.json").read_text())
    eligibility={s["case"]:{x["side"]:x["eligible"] for x in s["sides"]} for s in locking["screened"] if s["accepted"]}
    allrows=[];op=[];changed=[];layers=[];branches=[]
    for info in g:
        case=info["case"];d=a.cache/"kits23"/case;shape=tuple(info["shape"]);aff=np.asarray(info["affine"])
        for file in ("imaging.nii.gz","segmentation.nii.gz"):
            assert sha256(d/file)==sources[case,file]
        with np.load(a.cache/"model_cache"/(case+".npz"),allow_pickle=False) as archive:
            assert str(archive["case"])==case and str(archive["source_sha256"])==sources[case,"imaging.nii.gz"]
            assert str(archive["graph_sha256"])==expected_weights["models/organs.onnx"] and str(archive["weights_sha256"])==expected_weights["models/organs.onnx.data"]
            assert str(archive["axes"])=="LPS" and not bool(archive["used_fallback"])
            np.testing.assert_array_equal(archive["affine"],aff);model=archive["labels"]
            assert model.shape==shape and model.dtype==np.uint8
        ct=read(d/"imaging.nii.gz",shape,nib.load(d/"imaging.nii.gz").dataobj.dtype)
        seg=read(d/"segmentation.nii.gz",shape,np.uint8);assert set(np.unique(seg))<={0,1,2,3}
        for side in info["sides"]:
            left,right=slice(info["split"],None),slice(None,info["split"])
            own,opp=(left,right) if side=="left" else (right,left)
            gt=seg[:,:,own]!=0;occ=np.flatnonzero(gt.any(axis=(1,2)))
            ids=(3,23) if side=="left" else (2,24)
            classes,vols=components(seg,own,aff)
            native_counts=counts_for(model,seg,own,opp,ids) if a.variant=="baseline" else None
            for fraction in (.5,.25,.75):
                z=int(occ[round((len(occ)-1)*fraction)])
                seed=seed_plane(gt,z,shape,own)
                evidence.clear()
                result=algorithm.propose_renal_with_reference(ct,seed,z,affine=aff,organ_labels=model)
                default=result.mask
                all_options,options=apply_options(result,seed,z,own,opp,seg,occ)
                identity=dict(case=case,side=side,seed_fraction=fraction,seed_1based=z+1)
                branch_default=evidence.get("ct_branch_default_z0",())
                combined=tuple(sorted(set(branch_default)|set(evidence.get("ct_retagged_mass_z0",()))))
                assert tuple(getattr(result,"default_branch_slices",()))==combined
                assert bool(getattr(result,"used_hypodense_lobe",False))==bool(evidence.get("ct_attached_low_density_lobe_z0",()))
                assert bool(getattr(result,"used_competing_organ_trim",False))==bool(evidence.get("ct_competing_organ_trim_z0",()))
                if a.variant=="candidate" and fraction==.5 and eligibility[case][side]:
                    sidecar=a.cache/"renal_midpoint_tip_masks"/(sha256(a.release_json)[:18])
                    sidecar.mkdir(exist_ok=True,parents=True)
                    tip=occ[-2:]
                    path=sidecar/(case+"_"+side+".npz")
                    with path.open('xb') as f:
                        np.savez_compressed(f,case=case,side=side,seed_1based=z+1,source_1based=tip+1,source_sha256=sources[case,"imaging.nii.gz"],
                            transformer_lps=aff,grid_shape_zyx=shape,default_native_uint8=default[tip],freeze_sha256=sha256(a.release_json))

                branches.append(dict(**identity,variant=a.variant,fusion_reason=evidence.get("fusion_reason",""),observed_calls=json.dumps(evidence.get("observed_calls",{}),sort_keys=True),attached_low_density_lobe=" ".join(str(k+1) for k in evidence.get("ct_attached_low_density_lobe_z0",())),retagged_mass=" ".join(str(k+1) for k in evidence.get("ct_retagged_mass_z0",())),competing_organ_trim=" ".join(str(k+1) for k in evidence.get("ct_competing_organ_trim_z0",())),terminal_lobe=" ".join(str(k+1) for k in evidence.get("ct_terminal_lobe_z0",())),resolved_section=" ".join(str(k+1) for k in evidence.get("ct_resolved_section_z0",())),branch_probe_count=evidence.get("branch_probe_count",0),branch_default=" ".join(str(k+1) for k in branch_default),branch_optional=" ".join(str(k+1) for k in evidence.get("ct_branch_optional_z0",()))))
                op.extend([dict(**identity,variant=a.variant,**row) for row in options])
                methods=[(a.variant+"_default",default,None),(a.variant+"_all_optional",all_options,None)]
                if a.variant=="baseline":
                    methods.extend([("local",result.local_mask if result.used_model else default,None),
                                    ("native_kidney_cyst",model,ids)])
                for name,mask,native_ids in methods:
                    if native_ids is None:
                        np.testing.assert_array_equal(mask[z],seed[z])
                        c=counts_for(mask,seg,own,opp)
                    else:c=native_counts
                    vals=measured(c,z,float(aff[2,2]),len(info["sides"])==2)
                    gc,pc,tc,_=c
                    for k in np.flatnonzero((gc!=0)|(pc!=0)):
                        layers.append(dict(**identity,method=name,source_1based=int(k)+1,ref=int(gc[k]),tp=int(tc[k]),fp=int(pc[k]-tc[k]),fn=int(gc[k]-tc[k]),contralateral=int(c[3][k])))
                    if name.startswith(a.variant+"_"):diff_method(a.cache,a.variant,identity,name,mask,seg,own,c,changed)
                    tp=int(tc.sum());fp=int(pc.sum())-tp;fn=int(gc.sum())-tp
                    tissues=tissue_scores(mask,native_ids,classes,own,z)
                    cap=tumor_cap(mask,occ,seg,own,native_ids,side,eligibility[case])
                    assert sum(tissues[k+"_tp"] for k in ("parenchyma","tumor","cyst"))==tp
                    assert sum(tissues[k+"_nonseed_tp"] for k in ("parenchyma","tumor","cyst"))==vals["tp"]
                    allrows.append(dict(**identity,method=name,model_used=(True if native_ids else False if name=="local" else bool(result.used_model)),
                        optional_planes=len(options) if name in (a.variant+"_default",a.variant+"_all_optional") else 0,
                        native_voxel_volume_ml=float(abs(np.linalg.det(aff[:3,:3])))/1000,reference_tumor_ml=vols["2"],reference_cyst_ml=vols["3"],
                        spacing_z_mm=aff[2,2],full_tp=tp,full_fp=fp,full_fn=fn,full_dice=2*tp/(2*tp+fp+fn),**vals,**tissues,**cap))
                print(a.variant,case,side,fraction,flush=True)
                del seed,result,default,all_options,methods,mask
        del ct,seg,model
    table(a.output_directory/("renal_"+a.variant+"_layers.csv"),layers)
    table(a.output_directory/("renal_"+a.variant+"_branch.csv"),branches)
    if a.variant=="candidate": table(a.output_directory/"renal_changed_voxels.csv",changed,("case","side","seed_fraction","seed_1based","mode","source_1based","reference_voxels","new_tp","new_fp","new_fn","old_tp","old_fp","old_fn","gained_tp","lost_tp","added_fp","removed_fp","gained_tumor","lost_tumor"))
    table(a.output_directory/("renal_"+a.variant+".csv"),allrows)
    table(a.output_directory/("renal_"+a.variant+"_optional.csv"),op,
          ("case","side","seed_fraction","seed_1based","variant","source_1based","relative_to_last_ref","added_tp","added_fp","added_tumor_tp","added_cyst_tp","outside_any_reference_plane","contralateral_intersection"))


if __name__=="__main__":
    main()
