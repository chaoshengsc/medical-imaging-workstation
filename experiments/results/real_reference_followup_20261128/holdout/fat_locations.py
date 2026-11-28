"""Audit the location of frozen C3 candidates against their original source and manual reference."""
import argparse
import csv
import json
from pathlib import Path

import numpy as np
from scipy import ndimage

from compare_c3 import checked_load
from c3_pair import inspect_pair


def classify(hu, valid, spacing):
    gas = valid & (hu < -600)
    labels,_ = ndimage.label(gas)
    border_ids=np.unique(np.concatenate((labels[0],labels[-1],labels[:,0],labels[:,-1])))
    border_gas=np.isin(labels,border_ids[border_ids>0])
    closed_gas=gas & ~border_gas
    def near(mask, mm):
        return ndimage.distance_transform_edt(~mask,sampling=spacing)<=mm if mask.any() else np.zeros(mask.shape,bool)
    near_skin=near(border_gas,1.5)
    near_airway=near(closed_gas,1.5) & ~near_skin
    return {"external_air_interface":near_skin, "internal_air_interface":near_airway,
            "other":~(near_skin | near_airway)}


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    for item in ("cache","source_module","source_sha","score_csv","out"):
        ap.add_argument(item)
    args=ap.parse_args();root=Path(args.cache);out=Path(args.out)
    module=checked_load(Path(args.source_module),args.source_sha,"verified_anatomy_final")
    old=checked_load(root/"baseline_fat.py","a0d53d24d23919f112e7727c2b2841824a6f0300544900724363b694551848f6","verified_anatomy_old")
    sel=json.loads((root/"c3"/"selection.json").read_text())
    expected={int(row["public_subject"]):row for row in csv.DictReader(Path(args.score_csv).open())}
    rows=[]
    for subject in sel["attempts"]:
        if not subject["accepted"]:
            continue
        idx=subject["public_subject"]
        d=root/"c3"/subject["case"]
        path,src,gt,tag,sp,err,tag_err=inspect_pair(d)
        hu=src.volume[0]
        valid=old._valid_hu_samples(hu,src.datasets[0])
        p=old.fat_mask(src)[0]!=0
        n=module.fat_mask(src)[0]!=0
        regions=classify(hu,valid,sp)
        assert np.all(sum(v.astype(int) for v in regions.values())==1)
        assert int((p&~n&~gt).sum())==int(expected[idx]["lost_nonreference"])
        assert int((p&~n&gt).sum())==int(expected[idx]["lost_reference"])
        for name,region in regions.items():
            new_fp=n&~gt&region
            bone=valid&(hu>200)
            in_bone=ndimage.binary_fill_holes(bone)&~bone
            gd=ndimage.distance_transform_edt(~gt,sampling=sp)
            rows.append(dict(public_subject=idx,region=name, fp_old=int(np.sum(p&~gt&region)),
                fp_new=int(new_fp.sum()),removed_fp=int(np.sum(p&~n&~gt&region)),added_fp=int(np.sum(n&~p&~gt&region)),
                lost_reference=int(np.sum(p&~n&gt&region)),gained_reference=int(np.sum(n&~p&gt&region)),
                fp_within_1mm_reference=int(np.sum(new_fp&(gd<=1))),fp_over_3mm_reference=int(np.sum(new_fp&(gd>3))),
                fp_in_closed_bone_proxy=int(np.sum(new_fp&in_bone)),fp_on_annotated_muscle=int(np.sum(new_fp&(tag==1)))))
    with out.open("x",newline="") as f:
        w=csv.DictWriter(f,rows[0]);w.writeheader();w.writerows(rows)


if __name__=="__main__":
    main()
