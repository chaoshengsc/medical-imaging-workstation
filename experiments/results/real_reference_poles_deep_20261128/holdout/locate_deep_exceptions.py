"""Geometric review of remaining deep errors; no additional anatomy labels are assumed."""
import argparse
import csv
import json
from pathlib import Path
import numpy as np
from scipy import ndimage
from score_c3_deep import load_verified, regions
from experiments.real_reference_validation.holdout.c3_pair import inspect_pair

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    for key in ("cache","results"):
        ap.add_argument(key,type=Path)
    a=ap.parse_args();p,r=a.cache,a.results
    release=json.loads((r/"fat_release.json").read_text());assert release["old_case_retest_complete"]
    srcmod=load_verified(p/"frozen_fat.py",release["candidate_sha256"],"review_fat_regions")
    sel=json.loads((p/"c3/selection.json").read_text())
    prior={int(x["public_subject"]):x for x in csv.DictReader((r/"fat_five_paired.csv").open())
           if x["region"]=="deep" and x["contrast"]=="soft_vs_default"}
    out=[];losses=[]
    for rec in sel["attempts"]:
        if not rec["accepted"]:
            continue
        pid=rec["public_subject"]
        d=p/"c3"/rec["case"];_,src,g,tag,sp,e,te=inspect_pair(d)
        hu=src.volume[0];valid=srcmod._valid_hu_samples(hu,src.datasets[0])
        geo=regions(hu,valid,sp);deep=geo["deep"]
        q=srcmod.fat_mask(src)[0]!=0
        soft=srcmod._exclude_supported_marrow(q,hu,valid,sp)
        removed=q & ~soft
        fp=soft & deep & ~g
        lost=removed & g & deep
        assert int(lost.sum())==int(prior[pid]["gt_lost"]) and int(fp.sum())==int(prior[pid]["new_fp"])
        dref=ndimage.distance_transform_edt(~g,sampling=sp)
        da=ndimage.distance_transform_edt(~(valid & (hu< -600)),sampling=sp)
        mineral=valid & (hu>=250)
        dm=ndimage.distance_transform_edt(~mineral,sampling=sp)
        rings=ndimage.binary_fill_holes(mineral,structure=np.ones((3,3),bool)) & ~mineral
        ringlabels,n=ndimage.label(rings)
        reflab,ng=ndimage.label(g)
        row=dict(public_subject=pid,soft_deep_fp=int(fp.sum()),residual_le1mm_true_fat=int((fp & (dref<=1)).sum()),
                 residual_1_to_3mm_true_fat=int((fp & (dref>1) & (dref<=3)).sum()),
                 residual_over3mm_true_fat=int((fp & (dref>3)).sum()),residual_within_250HU_closed_wall=int((fp & rings).sum()),
                 residual_le1mm_mineral=int((fp & (dm<=1)).sum()),residual_on_manual_muscle=int((fp & (tag==1)).sum()))
        out.append(row)
        for y,x in np.argwhere(lost):
            ring_id=ringlabels[y,x];group=(ringlabels==ring_id) if ring_id else np.zeros(hu.shape,bool)
            ref_id=reflab[y,x];carea=int(np.count_nonzero(reflab==ref_id))
            losses.append(dict(public_subject=pid,source_pixel_y=int(y),source_pixel_x=int(x),hu=float(hu[y,x]),
                distance_to_air_mm=float(da[y,x]),distance_to_mineral_mm=float(dm[y,x]),tag_value=int(tag[y,x]),
                connected_reference_fat_voxels=carea,closed_mineral_cavity_px=int(group.sum()),
                lost_reference_in_same_cavity=int((group & lost).sum()),removed_nonreference_in_same_cavity=int((group & removed & ~g).sum())))
    with (r/"fat_deep_spatial_review.json").open("x") as f:
        json.dump(dict(remaining=out,new_reference_losses=losses,interpretation="Closed HU>=250 cortical geometry and distance to manual fat are image proxies. Dataset provides fat and muscle labels, not an independent marrow label. Errors use released manual LABEL 5."),f,indent=2)

if __name__=="__main__":
    main()
