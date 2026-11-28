"""Disclosed KiTS23 cohorts: native geometry, upper-pole anatomy, and fixed-start retests."""
import csv
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
PREVIOUS = ROOT / "experiments/results/real_reference_mass_fat_20261128"
PREVIOUS_CACHE = ROOT / "experiments/.seg3d_cache/real_reference_mass_fat_20261128"
sys.path.insert(0, str(ROOT / "experiments/results/real_reference_poles_deep_20261128"))
import score_known_kidneys as scorer

previous_paths = scorer.paths


def paths(number, case):
    if number in (30,32,41,44):
        cohort = ROOT / "experiments/.seg3d_cache/renal_mass_fat_refine_20261128"
        return cohort, cohort / "model_cache" / (case + ".npz")
    if 22 <= number <= 24:
        cohort = scorer.REPEAT / "repaired_holdout_00022_00024"
        return cohort, cohort / "model_cache" / (case + ".npz")
    if 25 <= number <= 29:
        cohort = PREVIOUS_CACHE if number <= 27 else PREVIOUS_CACHE / "thick_supplement"
        return cohort, cohort / "model_cache" / (case + ".npz")
    return previous_paths(number, case)


def upper_anatomy(output):
    records=[]
    for number in range(30):
        case=f"case_{number:05d}"
        cohort,_=paths(number,case)
        folder=cohort/"kits23"/case
        shape,aff=scorer.data.geometry(folder/"imaging.nii.gz")
        label_shape,label_aff=scorer.data.geometry(folder/"segmentation.nii.gz")
        assert shape==label_shape
        np.testing.assert_allclose(aff,label_aff,atol=1e-5,rtol=0)
        gt=scorer.data.read(folder/"segmentation.nii.gz",shape,np.uint8)
        if number<3:
            split=scorer.split_reference(gt)
        elif number==15:
            split=json.loads((cohort/"gui_seed_and_geometry.json").read_text())["split_sagittal_x"]
        else:
            split=next(r for r in json.loads((cohort/"kidney_preflight.json").read_text()) if r["case"]==case)["split"]
        area=np.linalg.norm(np.cross(aff[:3,0],aff[:3,1]))
        for side,cols in (("right",slice(None,split)),("left",slice(split,None))):
            if number==15 and side!=json.loads((cohort/"gui_seed_and_geometry.json").read_text())["side"]:
                continue
            gv=gt[:,:,cols]
            occupied=np.flatnonzero((gv!=0).any(axis=(1,2)))
            if not len(occupied): continue
            top=int(occupied[-1])
            g=gv[max(0,top-1):top+1]
            n=int(np.count_nonzero(g)); tumor=int(np.count_nonzero(g==2))
            tumor_layers=np.flatnonzero((gv==2).any(axis=(1,2)))
            records.append(dict(case=case,side=side,layer_spacing_mm=round(float(aff[2,2]),4),
                         superior_1based=top+1,terminal_two_reference_px=n,terminal_two_tumor_px=tumor,
                         terminal_two_tumor_area_sum_mm2=round(tumor*float(area),3),terminal_two_tumor_fraction=round(tumor/n,4),
                         tumor_to_top_mm=round(float((top-tumor_layers[-1])*aff[2,2]),3) if len(tumor_layers) else None))
    with Path(output).open("x",newline="") as stream:
        w=csv.DictWriter(stream,records[0],lineterminator="\n");w.writeheader();w.writerows(records)
    print([(r["case"],r["side"],r["terminal_two_tumor_fraction"]) for r in records if r["terminal_two_tumor_area_sum_mm2"]>=25 and r["terminal_two_tumor_fraction"]>=.10])


if __name__=="__main__":
    if sys.argv[1]=="upper-anatomy":
        upper_anatomy(sys.argv[2])
    else:
        scorer.paths=paths
        scorer.main()
