"""Paired evaluation on the previously disclosed KiTS23 kidney contours.
Supply the frozen implementation and an unused results directory. Each case
writes a standalone CSV so that an interrupted full cohort can be resumed.
"""

import argparse
import csv
import json
import sys
from pathlib import Path

import nibabel as nib
import numpy as np

from experiments.real_reference_validation.holdout import audit_kidney as data
from experiments.real_reference_validation.kits23_single_slice import split_reference

sys.path.insert(0, str(Path(__file__).resolve().parent / "holdout"))
from score_renal_poles import counts_for, digest, measured, seed_plane
from score_c3_deep import load_verified

CACHE = Path("experiments/.seg3d_cache")
EARLIER = CACHE / "real_reference_20261127"
REFERENCE = CACHE / "real_reference_20261128"
REPEAT = CACHE / "real_reference_poles_deep_20261128"
FOLLOW = CACHE / "real_reference_followup_20261128"


def paths(number, case):
    if 16 <= number <= 21:
        cohort = REPEAT if number < 19 else REPEAT / "replication_00019_00021"
        return cohort, cohort / "model_cache" / (case + ".npz")
    if not 0 <= number <= 15:
        raise ValueError("Only previously disclosed cohorts are available here")
    independent = EARLIER / "independent_holdout"
    cohorts = [
        EARLIER,
        independent,
        independent / "kidney_round2",
        independent / "kidney_round3",
        REFERENCE / "holdout",
        REFERENCE / "gui_demo_00015",
    ]
    cohort = cohorts[min(number // 3, 5)]
    prior = FOLLOW / "organ_priors" / (case + ".npz")
    if number == 8:
        prior = EARLIER / "verified_workstation_model/kidney_reference_00008.npz"
    elif number in (12, 13, 14):
        prior = cohort / "model_cache" / (case + ".npz")
    elif number == 15:
        prior = REPEAT / "dev/prior15.npz"
    return cohort, prior


def evaluate(number, module, include_local, implementation_sha, include_optional=False):
    case = f"case_{number:05d}"
    cohort, prior = paths(number, case)
    folder = cohort / "kits23" / case
    ctpath, gtpath = folder / "imaging.nii.gz", folder / "segmentation.nii.gz"
    manifest = folder.parent / ("public_files.json" if number < 3 else "selection.json")
    hashes = {e["file"]: e["sha256"] for e in json.loads(manifest.read_text()) if e["case"] == case}
    for f in (ctpath, gtpath):
        assert digest(f) == hashes[f.name]
    shape, aff = data.geometry(ctpath)
    label_shape, label_aff = data.geometry(gtpath)
    assert shape == label_shape
    np.testing.assert_allclose(aff, label_aff, rtol=0, atol=1e-5)
    with np.load(prior, allow_pickle=False) as cached:
        model = cached["labels"]
        assert model.shape == shape and model.dtype == np.uint8
        np.testing.assert_allclose(aff, cached["affine"], rtol=0, atol=1e-5)
        if number != 8:
            assert (
                str(cached["case"]) == case and str(cached["source_sha256"]) == hashes[ctpath.name]
            )
            model_files = {
                row.split()[1]: row.split()[0]
                for row in Path("models/CHECKSUMS.sha256").read_text().splitlines()
                if row.strip() and not row.startswith("#")
            }
            assert str(cached["graph_sha256"]) == model_files["models/organs.onnx"]
            assert str(cached["weights_sha256"]) == model_files["models/organs.onnx.data"]
            assert str(cached["axes"]) == "LPS" and not bool(cached["used_fallback"])
        else:
            # The legacy generator explicitly loaded this case and wrote a new cache once,
            # after verifying source/GT native geometry and that the CPU model did not fall back.
            assert (
                hashes[ctpath.name]
                == "ae2719417e36da5689aade422a0b94bd896c4b33d7897ff3ab7e30129ae119c6"
            )
            assert (
                digest(prior) == "5536c426ca0c824e7c246d75f60ac52f1c5e853b9b630b7f32718dfbee134515"
            )
    gt = data.read(gtpath, shape, np.uint8)
    ct = data.read(ctpath, shape, nib.load(ctpath).dataobj.dtype)
    assert np.allclose(aff[:3, :3], np.diag(np.diag(aff[:3, :3])), atol=1e-6) and aff[2, 2] > 0
    if number < 3:
        split, sides = split_reference(gt), ["left", "right"]
    elif number == 15:
        info = json.loads((cohort / "gui_seed_and_geometry.json").read_text())
        split, sides = info["split_sagittal_x"], [info["side"]]
    else:
        info = next(
            r
            for r in json.loads((cohort / "kidney_preflight.json").read_text())
            if r["case"] == case
        )
        split, sides = info["split"], info["sides"]
    for side in sides:
        left, right = slice(split, None), slice(None, split)
        own, opposite = (left, right) if side == "left" else (right, left)
        truth = gt[:, :, own] != 0
        occupied = np.flatnonzero(truth.any(axis=(1, 2)))
        for frac in (0.25,) if number == 15 else (0.5, 0.25, 0.75):
            z = int(occupied[round((len(occupied) - 1) * frac)])
            seed = seed_plane(truth, z, shape, own)
            result = module.propose_renal_with_reference(
                ct, seed, z, affine=aff, organ_labels=model
            )
            local = result.local_mask if result.used_model else result.mask
            np.testing.assert_array_equal(result.mask[z], seed[z])
            assisted = counts_for(result.mask, gt, own, opposite)
            variants = [("assisted", assisted, result.used_model)]
            if include_local:
                np.testing.assert_array_equal(local[z], seed[z])
                variants.append(("local", counts_for(local, gt, own, opposite), False))
            extra_fields = {}
            if include_optional:
                expanded = assisted.copy()
                positions = []
                hit_planes = 0
                for k, plane in result.optional_cap_planes:
                    assert k != z and k not in positions and 0 <= k < shape[0]
                    assert plane.shape == shape[1:] and plane.dtype == seed.dtype and plane.any()
                    assert not result.mask[k].any() and not seed[k].any()
                    positions.append(k)
                    expanded[:, k] = counts_for(plane[None], gt[k : k + 1], own, opposite)[:, 0]
                    hit_planes += int(expanded[2, k] > 0)
                added = expanded - assisted
                extra_fields = dict(
                    optional_layers_1based=",".join(str(k + 1) for k in positions),
                    optional_layers=len(positions),
                    optional_layers_with_overlap=hit_planes,
                    optional_added_tp=int(added[2].sum()),
                    optional_added_fp=int(added[1].sum() - added[2].sum()),
                )
                variants.append(("all_optional", expanded, result.used_model))
            for name, c, used in variants:
                metrics = measured(c, z, aff[2, 2], number != 5)
                end_keys = ("upper_two_dice", "upper_two_tp", "upper_two_fp", "upper_two_fn")
                common_endpoint_fields = {key: metrics.pop(key) for key in end_keys}
                yield dict(
                    case=case,
                    side=side,
                    seed_fraction=frac,
                    method=name,
                    source_sha256=implementation_sha,
                    used_model=bool(used),
                    seed_1based=z + 1,
                    spacing_z_mm=aff[2, 2],
                    **common_endpoint_fields,
                    **metrics,
                    **extra_fields,
                )
            del result, local, seed, variants


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("candidate", type=Path)
    p.add_argument("sha256")
    p.add_argument("output", type=Path)
    p.add_argument("cases", type=int, nargs="+")
    p.add_argument("--local", action="store_true")
    p.add_argument("--optional", action="store_true")
    args = p.parse_args()
    mod = load_verified(args.candidate, args.sha256, "renal_frozen_known")
    args.output.mkdir(parents=True, exist_ok=True)
    for i in args.cases:
        target = args.output / f"case_{i:05d}.csv"
        if target.exists():
            with target.open() as f:
                rows = list(csv.DictReader(f))
            assert rows and all(r["source_sha256"] == args.sha256 for r in rows)
            continue
        rows = list(evaluate(i, mod, args.local, args.sha256, args.optional))
        with target.open("x", newline="") as f:
            w = csv.DictWriter(f, rows[0])
            w.writeheader()
            w.writerows(rows)
        print(target, len(rows), flush=True)


if __name__ == "__main__":
    main()
