"""Replay the two frozen soft-tissue methods on the previously disclosed C3 and SAROS planes."""
import argparse
import csv
import hashlib
import importlib.util
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import nibabel as nib
import numpy as np
from scipy import ndimage


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_table(path, rows):
    with path.open("x", newline="") as output:
        writer = csv.DictWriter(output, rows[0])
        writer.writeheader()
        writer.writerows(rows)


def c3_cases(cache):
    groups = [
        (range(1, 6), "development20", "real_reference_20261127/fat_c3"),
        (list(range(6, 10)) + [11], "development20", "real_reference_20261127/independent_holdout/fat_c3"),
        (range(12, 17), "development20", "real_reference_20261127/independent_holdout/fat_round2"),
        (range(17, 22), "development20", "real_reference_20261127/independent_holdout/fat_round3"),
        (range(27, 32), "disclosed246_250", "real_reference_poles_deep_20261128/c3"),
        (range(32, 37), "disclosed251_255", "real_reference_mass_fat_20261128/c3"),
        (range(37, 42), "disclosed256_260", "real_reference_mass_fat_20261128/fat_v9_256_260/c3"),
    ]
    for indices, group, subfolder in groups:
        folder = cache / subfolder
        for index in indices:
            case = f"case{index:02d}"
            if index >= 27:
                members = json.loads((folder / "selection.json").read_text())["attempts"]
                match = [r for r in members if r["accepted"] and r["case"] == case]
                assert len(match) == 1 and match[0]["public_subject"] == index + 219
            yield group, case, folder / case


def score_c3(cache, old, new):
    from experiments.real_reference_validation.holdout.c3_pair import inspect_pair

    for group, case, folder in c3_cases(cache):
        _, src, gt, tag, spacing, corner, tag_corner = inspect_pair(folder)
        assert corner < .001 and tag_corner < .06 and np.array_equal(gt, tag == 5)
        plane = src.volume[0]
        valid = old._valid_hu_samples(plane, src.datasets[0])
        deep = ndimage.distance_transform_edt(~(valid & (plane < -600)), sampling=spacing) > 1.5
        distance = ndimage.distance_transform_edt(~gt, sampling=spacing)
        a, b = [m.fat_mask(src, soft_tissue_only=True)[0] != 0 for m in (old, new)]
        np.testing.assert_array_equal(old.fat_mask(src), new.fat_mask(src))
        assert np.all(~b | a)
        row = dict(group=group, case=case, reference=int(gt.sum()), generic_equal=True,
                   corner_error_mm=round(corner, 8), tag_corner_error_mm=round(tag_corner, 8))
        for name, pred in [("v9", a), ("v10", b)]:
            tp, fp, fn = [(int(r.sum())) for r in (pred & gt, pred & ~gt, ~pred & gt)]
            row.update({name + "_tp": tp, name + "_fp": fp, name + "_fn": fn,
                        name + "_deep_fp": int((pred & deep & ~gt).sum()),
                        name + "_deep_fn": int((~pred & deep & gt).sum()),
                        name + "_dice": 2 * tp / (2 * tp + fp + fn)})
        removed = a & ~b
        row.update(gt_lost=int((removed & gt).sum()), gt_regained=int((~a & b & gt).sum()),
                   fewer_far_deep=int((removed & deep & (distance > 3)).sum()),
                   fewer_within1mm_deep=int((removed & deep & ~gt & (distance <= 1)).sum()),
                   removed_cm2=float(removed.sum() * np.prod(spacing) / 100))
        yield row


def selected_model(module, planes):
    def predict(src):
        mask = np.zeros(src.volume.shape, np.uint8)
        for k in planes:
            affine = src.affine.copy()
            affine[:3, 3] += k * src.affine[:3, 2]
            one = replace(src, affine=affine, volume=src.volume[k:k + 1], datasets=(src.datasets[k],))
            mask[k] = module.fat_mask(one, soft_tissue_only=True)[0]
        return mask
    return SimpleNamespace(fat_mask=predict)


def main(args):
    sys.path.insert(0, str(args.repo))
    sys.path.insert(0, str(args.repo / "experiments/real_reference_validation"))
    import saros_subcutaneous
    cache = args.repo / "experiments/.seg3d_cache"
    old = load_module(args.v9, "fixed_v9")
    new = load_module(args.v10, "fixed_v10")
    args.out.mkdir(parents=True, exist_ok=True)
    c3 = list(score_c3(cache, old, new))
    write_table(args.out / "c3_v9_v10_35.csv", c3)
    abdomen = cache / "real_reference_followup_20261128/saros"
    protocol = json.loads((abdomen / "preregistration.json").read_text())
    rows = []
    for i, item in enumerate(protocol["cases"], 1):
        folder = abdomen / item["id"]
        ref = np.asanyarray(nib.load(folder / "body-regions.nii.gz").dataobj).T
        planes = np.flatnonzero(np.any(ref == 3, axis=(1, 2)))
        models = [selected_model(m, planes) for m in (old, new)]
        for row in saros_subcutaneous.score_case(folder, item, models):
            row["case"] = f"SAROS-{i}"
            rows.append(row)
    assert len(c3) == 35 and len(rows) == 45
    write_table(args.out / "saros_v9_v10_45.csv", rows)
    print("Source SHA256", *[hashlib.sha256(p.read_bytes()).hexdigest() for p in [args.v9, args.v10]])
    for name in dict.fromkeys(r["group"] for r in c3):
        rs = [r for r in c3 if r["group"] == name]
        print(name, {k: sum(r[k] for r in rs) for k in ["v9_fp", "v10_fp", "v9_deep_fp", "v10_deep_fp", "gt_lost", "gt_regained"]})
    print("SAROS", {k: sum(r[k] for r in rows) for k in ["old_selected_subcut", "new_selected_subcut", "removed_total", "removed_in_subcut", "removed_in_deeper_subcut", "removed_in_abdominal_cavity"]})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("repo", "v9", "v10", "out"):
        parser.add_argument("--" + arg, type=Path, required=True)
    main(parser.parse_args())
