"""Evaluate the prescribed C3 masks on source-aligned native planes with no resampling."""
import argparse
import csv
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
from scipy import ndimage

from experiments.real_reference_validation.holdout.c3_pair import inspect_pair
from experiments.real_reference_validation.holdout.audit_c3 import metrics


def load_verified(path, expected, key):
    assert hashlib.sha256(path.read_bytes()).hexdigest() == expected
    spec = importlib.util.spec_from_file_location(key, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


def regions(hu, valid, spacing):
    air=valid & (hu < -600)
    labels,_=ndimage.label(air)
    border=np.unique(np.r_[labels[0],labels[-1],labels[:,0],labels[:,-1]])
    external=np.isin(labels,border[border>0])
    internal=air & ~external

    def near(mask):
        if not mask.any():
            return np.zeros(mask.shape,dtype=bool)
        return ndimage.distance_transform_edt(~mask,sampling=spacing)<=1.5

    skin=near(external)
    airway=~skin & near(internal)
    deep=~(skin | airway)
    assert np.all(skin.astype(int)+airway.astype(int)+deep.astype(int)==1)
    return {"all": np.ones(hu.shape,bool),"deep":deep,"skin_air":skin,"cavity_air":airway}


def compare(gt,p,q,scope):
    ref=gt & scope
    old_tp=int(np.count_nonzero(p & ref))
    new_tp=int(np.count_nonzero(q & ref))
    old_fp=int(np.count_nonzero(p & ~gt & scope))
    new_fp=int(np.count_nonzero(q & ~gt & scope))
    recovered=int(np.count_nonzero(q & ~p & ref))
    lost=int(np.count_nonzero(p & ~q & ref))
    removed_fp=int(np.count_nonzero(p & ~q & ~gt & scope))
    added_fp=int(np.count_nonzero(q & ~p & ~gt & scope))
    assert old_tp+recovered-lost==new_tp and old_fp+added_fp-removed_fp==new_fp
    return dict(reference=int(ref.sum()),old_tp=old_tp,new_tp=new_tp,old_fp=old_fp,new_fp=new_fp,
                old_fn=int(ref.sum())-old_tp,new_fn=int(ref.sum())-new_tp,fp_removed=removed_fp,
                fp_added=added_fp,gt_lost=lost,gt_recovered=recovered)


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    for arg in ("cache","candidate","freeze_receipt","output"):
        ap.add_argument(arg,type=Path)
    a=ap.parse_args()
    freeze=json.loads(a.freeze_receipt.read_text())
    assert freeze["old_case_retest_complete"] and freeze["modality"]=="fat"
    old=load_verified(a.cache/"old_fat.py","b77449bc4793d98af0fe66c6808945dbf02209c0f35a01b0b224824aa4b66e93","accepted_f79c47f_fat")
    new=load_verified(a.candidate,freeze["candidate_sha256"],"frozen_new_deep_fat")
    root=a.cache/"c3";manifest=json.loads((root/"selection.json").read_text())
    for rec in manifest["members"]:
        f=root/f"case{rec['case']:02d}"/rec["role"]
        assert hashlib.sha256(f.read_bytes()).hexdigest()==rec["sha256"]
    records=[]
    for who in manifest["attempts"]:
        if not who["accepted"]:
            continue
        d=root/who["case"]
        _,src,gt,tag,spacing,nerror,terror=inspect_pair(d)
        assert nerror<.001 and terror<.06
        p=old.fat_mask(src)[0]!=0
        config=freeze["modes"]
        assert set(config)=={"default","soft"} and config["default"]=={"function":"fat_mask","kwargs":{}}
        predictions={}
        for mode,variant in config.items():
            fn=getattr(new,variant["function"])
            predictions[mode]=fn(src,**variant["kwargs"])[0]!=0
        assert set(predictions)=={"default","soft"}
        assert all(v.shape==p.shape==gt.shape for v in predictions.values())
        hu=src.volume[0]
        valid=old._valid_hu_samples(hu,src.datasets[0])
        groups=regions(hu,valid,spacing)
        for contrast,p,q in (("default_vs_old",p,predictions["default"]),
                             ("soft_vs_old",p,predictions["soft"]),
                             ("soft_vs_default",predictions["default"],predictions["soft"])):
            for name,scope in groups.items():
                item=compare(gt,p,q,scope)
                for version in ("old","new"):
                    tp,fp,fn=[item[version+"_"+k] for k in ("tp","fp","fn")]
                    item[version+"_dice"]=2*tp/(2*tp+fp+fn) if 2*tp+fp+fn else None
                    item[version+"_recall"]=tp/(tp+fn) if tp+fn else None
                    item[version+"_area_bias_cm2"]=(fp-fn)*float(np.prod(spacing))/100
                if name=="all":
                    for version,mask in (("old",p),("new",q)):
                        legacy=metrics(gt,mask,spacing,hu,tag)
                        for k in ("tp","fp","fn","dice","recall"):
                            assert legacy[k]==item[version+"_"+k]
                records.append(dict(contrast=contrast,public_subject=who["public_subject"],region=name,pixel_area_mm2=float(np.prod(spacing)),**item))
    assert len(records)==60
    with a.output.open("x",newline="") as f:
        writer=csv.DictWriter(f,records[0]);writer.writeheader();writer.writerows(records)


if __name__=="__main__":
    main()
