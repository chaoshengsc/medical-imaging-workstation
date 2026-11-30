"""Compare old and updated soft-tissue fat on five disclosed same-plane manual masks."""

import argparse
import csv
import hashlib
import json
import sys
from pathlib import Path

import numpy as np
from scipy import ndimage as ndi

from experiments.real_reference_validation.holdout.c3_pair import inspect_pair

PREVIOUS = Path(__file__).resolve().parents[1] / "real_reference_poles_deep_20261128"
sys.path.insert(0, str(PREVIOUS / "holdout"))
from score_c3_deep import compare, load_verified, regions


def evaluate(folder, old, new):
    manifest = json.loads((folder / "selection.json").read_text())
    for item in manifest["members"]:
        path = folder / f"case{item['case']:02d}" / item["role"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == item["sha256"]
    subjects = [r for r in manifest["attempts"] if r["accepted"]]
    assert [r["public_subject"] for r in subjects] == list(range(246, 251))
    for r in subjects:
        _, src, gt, tag, spacing, nerr, terr = inspect_pair(folder / r["case"])
        assert nerr < 0.001 and terr < 0.06
        assert np.array_equal(tag == 5, gt)
        hu = src.volume[0]
        depth = regions(hu, old._valid_hu_samples(hu, src.datasets[0]), spacing)
        base = old.fat_mask(src, soft_tissue_only=True)[0] != 0
        pred = new.fat_mask(src, soft_tissue_only=True)[0] != 0
        assert gt.shape == base.shape == pred.shape
        distance = ndi.distance_transform_edt(~gt, sampling=spacing)
        for name, reg in depth.items():
            m = compare(gt, base, pred, reg)
            far = reg & (distance > 3.0)
            yield dict(
                public_subject=r["public_subject"],
                region=name,
                **m,
                pixel_area_mm2=float(np.prod(spacing)),
                old_fp_more_than_3mm=int(np.count_nonzero(base & far)),
                new_fp_more_than_3mm=int(np.count_nonzero(pred & far)),
            )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("baseline", type=Path)
    p.add_argument("candidate", type=Path)
    p.add_argument("candidate_sha256")
    p.add_argument("output", type=Path)
    a = p.parse_args()
    old = load_verified(
        a.baseline, "f6171dcd784384214a115eb890bc9051f7d4e986e01d1b24482dbf344e0991d4", "fat_v7"
    )
    new = load_verified(a.candidate, a.candidate_sha256, "new_fat")
    folder = Path("experiments/.seg3d_cache/real_reference_poles_deep_20261128/c3")
    rows = list(evaluate(folder, old, new))
    a.output.parent.mkdir(parents=True, exist_ok=True)
    with a.output.open("x", newline="") as f:
        w = csv.DictWriter(f, rows[0])
        w.writeheader()
        w.writerows(rows)
    print(
        {
            k: sum(x[k] for x in rows if x["region"] == "deep")
            for k in ("old_fp", "new_fp", "old_fn", "new_fn", "gt_lost")
        }
    )
