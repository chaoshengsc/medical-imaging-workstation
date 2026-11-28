"""Restore the held-out seed plane for full-volume scoring without rerunning proposals."""
import argparse
import csv
import json
from pathlib import Path

import numpy as np
from experiments.real_reference_validation.holdout.audit_kidney import read


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("cache",type=Path)
    ap.add_argument("result_dir",type=Path)
    a=ap.parse_args()
    receipt=json.loads((a.result_dir/"renal_release.json").read_text())
    assert receipt["old_case_retest_complete"]
    rows=list(csv.DictReader((a.result_dir/"renal_five_paired.csv").open()))
    geometry=json.loads((a.cache/"kidney_preflight.json").read_text())
    out=[]
    for info in geometry:
        case=info["case"];shape=tuple(info["shape"]);split=info["split"]
        seg=read(a.cache/"kits23"/case/"segmentation.nii.gz",shape,np.uint8)
        with np.load(a.cache/"model_cache"/(case+".npz"),allow_pickle=False) as cached:
            assert str(cached["case"])==case and not bool(cached["used_fallback"])
            np.testing.assert_array_equal(cached["affine"],info["affine"])
            labels=cached["labels"]
        for row in (r for r in rows if r["case"]==case):
            z=int(row["seed_1based"])-1
            own=slice(split,None) if row["side"]=="left" else slice(None,split)
            g=seg[z,:,own]!=0
            if row["method"].startswith("native"):
                kidney,cyst=(3,23) if row["side"]=="left" else (2,24)
                plane=labels[z]==kidney
                if row["method"]=="native_model":
                    plane |= labels[z]==cyst
                stp=int(np.count_nonzero(plane[:,own] & g))
                sfp=int(plane.sum())-stp
            else:
                # The main scorer asserted byte equality to the true connected contour at this plane.
                stp=int(row["seed_voxels"]);sfp=0
            sfn=int(g.sum())-stp
            tp=int(row["tp"])+stp;fp=int(row["fp"])+sfp;fn=int(row["fn"])+sfn
            out.append(dict(case=case,side=row["side"],seed_fraction=row["seed_fraction"],method=row["method"],
                            seed_1based=z+1,seed_tp=stp,seed_fp=sfp,seed_fn=sfn,tp=tp,fp=fp,fn=fn,
                            dice=2*tp/(2*tp+fp+fn),recall=tp/(tp+fn)))
    for row in out:
        if row["method"].startswith("native"):
            same=[r for r in out if all(row[k]==r[k] for k in ("case","side","method"))]
            assert all((r["tp"],r["fp"],r["fn"])==(row["tp"],row["fp"],row["fn"]) for r in same)
    with (a.result_dir/"renal_full_volume.csv").open("x",newline="") as f:
        w=csv.DictWriter(f,out[0]);w.writeheader();w.writerows(out)


if __name__=="__main__":
    main()
