"""Generate and compare default / soft-tissue fat masks using isolated frozen processes."""
import argparse
import csv
import hashlib
import json
from pathlib import Path

import numpy as np
from scipy import ndimage
from experiments.results.real_reference_mass_fat_20261128.holdout.frozen_import import sha256, verified_import


def predict(cache,package,release_json,variant):
    release=json.loads(release_json.read_text())
    assert release["modality"]=="fat" and release["old_case_retest_complete"]
    mod=verified_import(package,release["packages"][variant],"fat")
    from experiments.real_reference_validation.holdout.c3_pair import inspect_pair
    root=cache/"c3";selection=json.loads((root/"selection.json").read_text())
    for m in selection["members"]:
        f=root/f"case{m['case']:02d}"/m["role"]
        assert sha256(f)==m["sha256"]
    output=Path(release["prediction_dirs"][variant])
    output.mkdir(exist_ok=False)
    for s in selection["attempts"]:
        if not s["accepted"]:
            continue
        d=root/s["case"]
        _,src,gt,tag,sp,e,te=inspect_pair(d)
        assert e<.001 and te<.06
        config=release["fat_mode_parameters"][variant]
        masks={mode:mod.fat_mask(src,**params)[0]!=0 for mode,params in config.items()}
        assert all(v.shape==gt.shape for v in masks.values())
        np.savez_compressed(output/(str(s["public_subject"])+".npz"),**masks,
                            image_sha256=sha256(d/"image.dcm"),source_affine=src.affine)


def compare(cache,release_json,output):
    from experiments.real_reference_validation.holdout.c3_pair import inspect_pair
    from experiments.results.real_reference_poles_deep_20261128.holdout.score_c3_deep import regions,compare as count
    release=json.loads(release_json.read_text())
    assert release["modality"]=="fat" and release["old_case_retest_complete"]
    coll=json.loads((cache/"c3"/"selection.json").read_text());out=[];extra=[]
    for s in coll["attempts"]:
        if not s["accepted"]:continue
        patient=s["public_subject"];d=cache/"c3"/s["case"]
        _,src,gt,tag,sp,e,te=inspect_pair(d)
        maps={}
        for run in ("baseline","candidate"):
            f=Path(release["prediction_dirs"][run])/(str(patient)+".npz")
            with np.load(f,allow_pickle=False) as data:
                assert str(data["image_sha256"])==sha256(d/"image.dcm")
                np.testing.assert_array_equal(src.affine,data["source_affine"])
                maps[run]={m:data[m] for m in ("default","soft")}
        hu=src.volume[0];ds=src.datasets[0];valid=np.isfinite(hu)
        pp=getattr(ds,"PixelPaddingValue",None)
        if pp is not None:
            span=sorted((int(pp),int(getattr(ds,"PixelPaddingRangeLimit",pp))))
            valid &= (ds.pixel_array<span[0]) | (ds.pixel_array>span[1])
        rg=regions(hu,valid,sp);dist_to_gt=ndimage.distance_transform_edt(~gt,sampling=sp)
        compartment,_=ndimage.label((hu>-500)&valid)
        size=np.bincount(compartment.ravel());assert len(size)>1
        envelope=ndimage.binary_fill_holes(compartment==np.argmax(size[1:])+1)
        rg["outside_body_proxy_over3mm"]=ndimage.distance_transform_edt(~envelope,sampling=sp)>3
        for name,old,new in (("soft_vs_"+release.get("labels",{}).get("baseline","v8")+"soft",maps["baseline"]["soft"],maps["candidate"]["soft"]),
                             ("default_vs_"+release.get("labels",{}).get("baseline","v8")+"default",maps["baseline"]["default"],maps["candidate"]["default"]),
                             ("new_soft_vs_new_default",maps["candidate"]["default"],maps["candidate"]["soft"])):
            for key,area in rg.items():
                item=count(gt,old,new,area)
                for which in ("old","new"):
                    tp,fp,fn=[item[which+"_"+k] for k in ("tp","fp","fn")]
                    item[which+"_dice"]=2*tp/(2*tp+fp+fn) if 2*tp+fp+fn else None
                    item[which+"_recall"]=tp/(tp+fn) if tp+fn else None
                    item[which+"_area_bias_cm2"]=(fp-fn)*float(np.prod(sp))/100
                out.append(dict(public_subject=patient,contrast=name,region=key,pixel_area_mm2=float(np.prod(sp)),**item))
            deep=rg["deep"]
            for band,start,end in (("within_1mm",-1,1),("1_to_3mm",1,3),("over_3mm",3,np.inf)):
                binarea=deep & (dist_to_gt>start) & (dist_to_gt<=end)
                delta=count(gt,old,new,binarea)
                extra.append(dict(public_subject=patient,contrast=name,deep_distance_to_manual=band,**delta))
    for target,rows in ((output,out),(output.with_name(output.stem+"_deep_distance.csv"),extra)):
        with target.open("x",newline="") as f:
            w=csv.DictWriter(f,rows[0]);w.writeheader();w.writerows(rows)


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__);s=cli.add_subparsers(dest="action",required=True)
    pred=s.add_parser("predict")
    for k in ("cache","package","release_json"):pred.add_argument(k,type=Path)
    pred.add_argument("variant",choices=("baseline","candidate"))
    comp=s.add_parser("compare")
    for k in ("cache","release_json","output"):comp.add_argument(k,type=Path)
    a=cli.parse_args()
    if a.action=="predict":predict(a.cache,a.package,a.release_json,a.variant)
    else:compare(a.cache,a.release_json,a.output)
