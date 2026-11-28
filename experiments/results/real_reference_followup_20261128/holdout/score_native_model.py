"""Native organ-model reference for both full-kidney and matched non-seed comparisons."""
import argparse
import json
import os
from pathlib import Path

import numpy as np

from score_candidate_renal import SourceBoundProposal, sha256, write_new_csv


def overlap_rows(seg, model, side, split, spacing_z):
    class_id = {"right": 2, "left": 3}[side]
    own, opp = (slice(None, split), slice(split, None)) if side == "right" else (slice(split,None), slice(None,split))
    row_counts = []
    for z in range(len(seg)):
        g = seg[z, :, own] != 0
        pred = model[z] == class_id
        row_counts.append((int(g.sum()), int(pred.sum()), int(np.count_nonzero(pred[:, own] & g)),
                           int(np.count_nonzero(pred[:,opp] & (seg[z,:,opp] != 0))), int(pred[:,opp].sum())))
    g, pred, tp, opp_tp, opposite_space = np.asarray(row_counts).T
    refz = np.flatnonzero(g)
    maskz = np.flatnonzero(pred)
    hitz = np.flatnonzero(tp)
    missed_low = int(np.count_nonzero(refz < hitz[0])) if len(hitz) else None
    missed_high = int(np.count_nonzero(refz > hitz[-1])) if len(hitz) else None
    for fraction in (None, .5, .25, .75):
        active = np.ones(len(seg),dtype=bool)
        z = None if fraction is None else int(refz[round((len(refz)-1)*fraction)])
        if z is not None:
            active[z] = False
        hits = int(tp[active].sum())
        fp = int(pred[active].sum())-hits
        fn = int(g[active].sum())-hits
        yield dict(side=side, mode="native_full_volume" if z is None else "native_excluding_seed_plane",
                   seed_fraction=fraction, seed_slice_1based=z+1 if z is not None else None,
                   tissue_class=class_id, tp=hits,fp=fp,fn=fn,dice=2*hits/(2*hits+fp+fn),
                   recall=hits/(hits+fn),precision=hits/(hits+fp) if hits+fp else None,
                   reference_first=int(refz[0])+1,reference_last=int(refz[-1])+1,
                   pred_first=int(maskz[0])+1 if len(maskz) else None,pred_last=int(maskz[-1])+1 if len(maskz) else None,
                   hit_layers=len(hitz),missed_layers=len(refz)-len(hitz),missed_inferior=missed_low,missed_superior=missed_high,
                   extra_inferior=int((maskz<refz[0]).sum()),extra_superior=int((maskz>refz[-1]).sum()),
                   extra_layer_voxels=int(pred[g==0].sum()),opposite_kidney_voxels=int(opp_tp[active].sum()),
                   opposite_hemispace_voxels=int(opposite_space[active].sum()),spacing_z_mm=float(spacing_z))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("cache",type=Path)
    ap.add_argument("output",type=Path)
    args=ap.parse_args()
    root=args.cache.resolve()
    os.environ["MUI_KITS_REFERENCE_CACHE"]=str(root)
    from experiments.real_reference_validation.holdout import audit_kidney as auditor
    geometry=json.loads((root/"kidney_preflight.json").read_text())
    files=json.loads((root/"kits23"/"selection.json").read_text())
    by_name={(r["case"],r["file"]):r for r in files}
    weights = {row.split()[1]:row.split()[0] for row in Path("models/CHECKSUMS.sha256").read_text().splitlines() if row and not row.startswith("#")}
    records=[]
    for x in geometry:
        case=x["case"]
        d=root/"kits23"/case
        for name in ("imaging.nii.gz","segmentation.nii.gz"):
            assert sha256(d/name)==by_name[case,name]["sha256"]
        bound=SourceBoundProposal(None,root/"model_cache"/(case+".npz"),case,by_name[case,"imaging.nii.gz"]["sha256"],x, weights["models/organs.onnx"],weights["models/organs.onnx.data"])
        seg=auditor.read(d/"segmentation.nii.gz",tuple(x["shape"]),np.uint8)
        for side in x["sides"]:
            for row in overlap_rows(seg,bound.labels,side,x["split"],x["affine"][2][2]):
                records.append(dict(case=case,**row))
                if len(x["sides"])!=2:
                    records[-1]["opposite_kidney_voxels"]="NA"
    write_new_csv(args.output,records)


if __name__ == "__main__":
    main()
