"""Recheck the renal lobe branch through the production entry point for two disclosed KiTS cases."""

import argparse
import csv
import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import patch

import nibabel as nib
import numpy as np


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def evaluate(repo):
    sys.path.insert(0, str(repo))
    sys.path.insert(0, str(repo / "experiments/results/real_reference_poles_deep_20261128/holdout"))
    from score_renal_poles import seed_plane

    from experiments.real_reference_validation.holdout.audit_kidney import read
    from workstation_ui.renal_tracking import propose_renal_with_reference

    cache = repo / "experiments/.seg3d_cache/renal_mass_fat_refine_20261128"
    manifest = json.loads((cache / "kidney_preflight.json").read_text())
    for case, target_side in (("case_00032", "right"), ("case_00044", "left")):
        meta = next(row for row in manifest if row["case"] == case)
        shape, affine, split = tuple(meta["shape"]), np.asarray(meta["affine"]), int(meta["split"])
        folder = cache / "kits23" / case
        img = folder / "imaging.nii.gz"
        gt_file = folder / "segmentation.nii.gz"
        np.testing.assert_allclose(
            nib.load(img).affine, nib.load(gt_file).affine, atol=0.00001, rtol=0
        )
        with np.load(cache / "model_cache" / (case + ".npz"), allow_pickle=False) as data:
            assert str(data["case"]) == case and digest(img) == str(data["source_sha256"])
            np.testing.assert_array_equal(affine, data["affine"])
            assert str(data["axes"]) == "LPS" and not bool(data["used_fallback"])
            labels = data["labels"]
        vol = read(img, shape, nib.load(img).dataobj.dtype)
        semantic = read(gt_file, shape, np.uint8)
        for side in ("right", "left"):
            own = slice(None, split) if side == "right" else slice(split, None)
            gt = semantic[:, :, own] != 0
            levels = np.flatnonzero(gt.any(axis=(1, 2)))
            tip = levels[-1]
            for fraction in (0.25, 0.5, 0.75):
                z = levels[round((len(levels) - 1) * fraction)]
                seed = seed_plane(gt, z, shape, own)
                with patch(
                    "workstation_ui.renal_terminal_lobe.terminal_branch_additions", return_value=[]
                ):
                    off = propose_renal_with_reference(
                        vol, seed, z, affine=affine, organ_labels=labels
                    )
                on = propose_renal_with_reference(vol, seed, z, affine=affine, organ_labels=labels)
                assert on.used_model and off.used_model
                p, q = off.mask != 0, on.mask != 0
                assert np.array_equal(on.mask[z], seed[z]) and np.array_equal(off.mask[z], seed[z])
                assert np.all(~p | q)
                changed = q & ~p
                local = changed[:, :, own]
                true = int((local & gt).sum())
                term = semantic[tip - 1 : tip + 1, :, own]
                new = local[tip - 1 : tip + 1]
                previous = p[tip - 1 : tip + 1, :, own]
                all_pre = np.flatnonzero(p.any(axis=(1, 2)))
                all_post = np.flatnonzero(q.any(axis=(1, 2)))
                assert np.array_equal(all_pre, all_post)
                yield dict(
                    case=case,
                    side=side,
                    role="target" if side == target_side else "contralateral",
                    fraction=fraction,
                    manual_source_1based=int(z + 1),
                    reference_top_1based=int(tip + 1),
                    default_top_1based=int(all_post[-1] + 1),
                    default_planes_equal=True,
                    last_two_tumor_reference=int((term == 2).sum()),
                    last_two_tumor_before=int((previous & (term == 2)).sum()),
                    last_two_tumor_after=int(((previous | new) & (term == 2)).sum()),
                    last_two_other_kidney_tp_added=int((new & (term != 2) & (term != 0)).sum()),
                    added_whole_kidney_tp=true,
                    lost_whole_kidney_tp=0,
                    added_outside_kidney=int(changed.sum()) - true,
                    changed_source_1based=json.dumps(
                        (np.flatnonzero(changed.any(axis=(1, 2))) + 1).tolist()
                    ),
                    seed_exact=True,
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rows = list(evaluate(args.repo))
    with args.output.open("x", newline="") as stream:
        writer = csv.DictWriter(stream, rows[0])
        writer.writeheader()
        writer.writerows(rows)
    for row in rows:
        print(
            row["case"],
            row["side"],
            row["fraction"],
            row["last_two_tumor_after"],
            row["added_whole_kidney_tp"],
            row["added_outside_kidney"],
        )
