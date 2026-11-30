"""Patient-space paired error counts for the three previously disclosed C3 cohorts."""
import argparse
import csv
import hashlib
import json
import sys
from pathlib import Path

import numpy as np
from scipy import ndimage as ndi
from experiments.real_reference_validation.holdout.c3_pair import inspect_pair

ROOT=Path(__file__).resolve().parents[3]
PREV=ROOT/"experiments/results/real_reference_poles_deep_20261128/holdout"
sys.path.insert(0,str(PREV))
from score_c3_deep import compare, load_verified, regions

OLDSHA="027bf3df9804edcc49e791f7a4d116f2e891b541f3a429808c5f031cdbcca2e1"
BASELINE=ROOT/"experiments/.seg3d_cache/real_reference_mass_fat_20261128/fat_v9_package/workstation_ui/object_masks.py"
CACHE=ROOT/"experiments/.seg3d_cache"
COHORTS=[
    (CACHE/"real_reference_poles_deep_20261128/c3",246),
    (CACHE/"real_reference_mass_fat_20261128/c3",251),
    (CACHE/"real_reference_mass_fat_20261128/fat_v9_256_260/c3",256),
]


def known_slices():
    for folder,start in COHORTS:
        manifest=json.loads((folder/"selection.json").read_text())
        for entry in manifest["members"]:
            path=folder/f"case{entry['case']:02d}"/entry["role"]
            assert hashlib.sha256(path.read_bytes()).hexdigest()==entry["sha256"]
        selected=[r for r in manifest["attempts"] if r["accepted"]]
        assert [r["public_subject"] for r in selected]==list(range(start,start+5))
        for row in selected:
            _,src,gt,tag,spacing,nerr,terr=inspect_pair(folder/row["case"])
            assert nerr<.001 and terr<.06
            np.testing.assert_array_equal(gt,tag==5)
            yield row["public_subject"],src,gt,spacing


def evaluate(candidate,sha,output):
    old=load_verified(BASELINE,OLDSHA,"old_fat_v9")
    new=load_verified(candidate,sha,"fat_candidate")
    rows=[]
    for patient,src,gt,spacing in known_slices():
        before=old.fat_mask(src,soft_tissue_only=True)[0].astype(bool)
        after=new.fat_mask(src,soft_tissue_only=True)[0].astype(bool)
        np.testing.assert_array_equal(old.fat_mask(src)[0],new.fat_mask(src)[0])
        distance=ndi.distance_transform_edt(~gt,sampling=spacing)
        valid=old._valid_hu_samples(src.volume[0],src.datasets[0])
        for label,region in regions(src.volume[0],valid,spacing).items():
            m=compare(gt,before,after,region)
            rows.append(dict(public_subject=patient,region=label,**m,
                old_fp_gt3mm=int(np.count_nonzero(before & ~gt & region & (distance>3))),
                new_fp_gt3mm=int(np.count_nonzero(after & ~gt & region & (distance>3))),
                source_sha256=sha))
    with output.open("x",newline="") as f:
        w=csv.DictWriter(f,rows[0],lineterminator="\n");w.writeheader();w.writerows(rows)
    for _,start in COHORTS:
        group=[r for r in rows if start<=r["public_subject"]<start+5 and r["region"]=="deep"]
        print(start,{k:sum(r[k] for r in group) for k in ("old_fp","new_fp","old_fn","new_fn","gt_lost","gt_recovered")})


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("candidate",type=Path);p.add_argument("sha");p.add_argument("output",type=Path)
    a=p.parse_args();evaluate(a.candidate,a.sha,a.output)
