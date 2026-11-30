"""Replay a frozen soft-tissue fat pair on the 45 disclosed C3 subjects and 45 SAROS planes."""

import argparse
import csv
import hashlib
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import nibabel as nib
import numpy as np
from scipy import ndimage

from experiments.real_reference_validation.holdout.c3_pair import inspect_pair
from experiments.results.renal56_58_fat_deep_20261128.holdout.fat_depth5mm import distance
from experiments.results.renal_mass_fat_refine_20261128.fat_dev.replay_v10 import (
    c3_cases,
    load_module,
    selected_model,
)


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cohort(cache):
    for group, case, folder in c3_cases(cache):
        case_id = int(case.removeprefix("case"))
        filename = "replacement_selection.json" if case_id == 11 else "selection.json"
        manifest = json.loads((folder.parent / filename).read_text())
        if "attempts" in manifest:
            subject = next(
                r["public_subject"]
                for r in manifest["attempts"]
                if r["case"] == case and r["accepted"]
            )
        else:
            record = next(
                r for r in manifest["selected"] if r["case"] == case_id and r["role"] == "image.dcm"
            )
            assert sha256(folder / "image.dcm") == record["sha256"]
            subject = int(re.search(r"(\d+)\.dcm$", record["member"])[1])
        yield subject, group, folder
    previous = cache / "renal_mass_fat_refine_20261128"
    for folder in (previous / "c3", previous / "fat_final_266_270/c3"):
        manifest = json.loads((folder / "selection.json").read_text())
        for record in manifest["attempts"]:
            if record["accepted"]:
                assert 261 <= record["public_subject"] <= 271
                yield record["public_subject"], "latest10", folder / record["case"]


def score_region(reference, old, new, area):
    lost = old & ~new
    added = new & ~old
    masks = dict(
        reference=reference,
        old_tp=old & reference,
        new_tp=new & reference,
        old_fp=old & ~reference,
        new_fp=new & ~reference,
        old_fn=~old & reference,
        new_fn=~new & reference,
        gt_lost=lost & reference,
        gt_recovered=added & reference,
        fp_removed=lost & ~reference,
        fp_added=added & ~reference,
    )
    return {name: int((mask & area).sum()) for name, mask in masks.items()}


def attribution(hu, valid, spacing, old, new, gas_method, marrow_method):
    gas = old & ~gas_method(old, hu, valid, spacing)
    marrow = old & ~marrow_method(old, hu, valid, spacing)
    removed = old & ~new
    return {
        "gas_removed": gas,
        "marrow_removed": marrow,
        "overlap_removed": gas & marrow,
        "joint_removed": removed,
        "joint_added": new & ~old,
        "interaction_vs_union": removed ^ (gas | marrow),
    }


def score_c3(baseline, final, gas_method, marrow_method, cache):
    members = list(cohort(cache))
    assert len(members) == len({r[0] for r in members}) == 45
    rows = []
    for subject, group, folder in members:
        _, src, ref, tag, spacing, corner, tag_corner = inspect_pair(folder)
        assert corner < 0.001 and tag_corner < 0.06 and np.array_equal(ref, tag == 5)
        hu = src.volume[0]
        valid = baseline._valid_hu_samples(hu, src.datasets[0])
        old, new = [
            module.fat_mask(src, soft_tissue_only=True)[0] != 0 for module in (baseline, final)
        ]
        np.testing.assert_array_equal(baseline.fat_mask(src), final.fat_mask(src))
        deep = ndimage.distance_transform_edt(~(valid & (hu < -600)), sampling=spacing) > 1.5
        far = ndimage.distance_transform_edt(~ref, sampling=spacing) > 3
        inside = valid & (distance(hu, valid, spacing) >= 5)
        scopes = dict(
            all=np.ones_like(ref),
            deep=deep,
            far_deep=deep & far,
            internal_deep=deep & inside,
            far_internal_deep=deep & far & inside,
        )
        parts = attribution(hu, valid, spacing, old, new, gas_method, marrow_method)
        for label, area in scopes.items():
            row = dict(
                public_subject=subject,
                group=group,
                region=label,
                image_reference_corner_mm=corner,
                tag_corner_mm=tag_corner,
                area_per_pixel_mm2=float(np.prod(spacing)),
                default_equal=True,
            )
            row.update(score_region(ref, old, new, area))
            row.update({k: int((part & area).sum()) for k, part in parts.items()})
            eligible = valid & (hu >= -190) & (hu <= -30)
            row.update(
                reference_above_minus30=int((area & valid & ref & (hu > -30)).sum()),
                reference_below_minus190=int((area & valid & ref & (hu < -190)).sum()),
                old_fn_inside_hu=int((area & eligible & ref & ~old).sum()),
                new_fn_inside_hu=int((area & eligible & ref & ~new).sum()),
            )
            rows.append(row)
    return rows


def saros_models(baseline, final, gas_method, marrow_method, planes):
    original = {}
    parts_by_plane = {}

    def predict_old(src):
        mask = selected_model(baseline, planes).fat_mask(src)
        original.update({k: mask[k] != 0 for k in planes})
        return mask

    def predict_final(src):
        mask = selected_model(final, planes).fat_mask(src)
        spacing = np.linalg.norm(src.affine[:3, [1, 0]], axis=0)
        for k in planes:
            hu = src.volume[k]
            valid = baseline._valid_hu_samples(hu, src.datasets[k])
            parts = attribution(
                hu, valid, spacing, original[k], mask[k] != 0, gas_method, marrow_method
            )
            parts_by_plane[k + 1] = {key: int(value.sum()) for key, value in parts.items()}
        return mask

    models = [SimpleNamespace(fat_mask=predict_old), SimpleNamespace(fat_mask=predict_final)]
    return models, parts_by_plane


def score_saros(baseline, final, gas_method, marrow_method, cache):
    sys.path.insert(0, str(Path("experiments/real_reference_validation").resolve()))
    import saros_subcutaneous

    root = cache / "real_reference_followup_20261128/saros"
    cases = json.loads((root / "preregistration.json").read_text())["cases"]
    rows = []
    for index, item in enumerate(cases, 1):
        folder = root / item["id"]
        ref = np.asanyarray(nib.load(folder / "body-regions.nii.gz").dataobj).T
        planes = np.flatnonzero(np.any(ref == 3, axis=(1, 2)))
        models, parts_by_plane = saros_models(baseline, final, gas_method, marrow_method, planes)
        for row in saros_subcutaneous.score_case(folder, item, models):
            row["case"] = f"SAROS-{index}"
            row.update(parts_by_plane[row["slice_1based"]])
            rows.append(row)
    assert len(rows) == 45
    assert sum(r["old_selected_subcut"] for r in rows) == 2347374
    assert sum(r["old_selected_deeper_subcut"] for r in rows) == 2181656
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cohort", choices=("c3", "saros"))
    for key in ("cache", "baseline", "candidate", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    for key in ("baseline-sha", "candidate-sha", "marrow-helper"):
        parser.add_argument("--" + key, required=True)
    args = parser.parse_args()
    assert (
        sha256(args.baseline) == args.baseline_sha and sha256(args.candidate) == args.candidate_sha
    )
    baseline = load_module(args.baseline, "frozen_baseline")
    final = load_module(args.candidate, "frozen_joint")
    scorer = score_c3 if args.cohort == "c3" else score_saros
    rows = scorer(
        baseline,
        final,
        final._exclude_small_gas_pockets,
        getattr(final, args.marrow_helper),
        args.cache,
    )
    assert (
        sha256(args.baseline) == args.baseline_sha and sha256(args.candidate) == args.candidate_sha
    )
    with args.output.open("x", newline="") as file:
        writer = csv.DictWriter(file, rows[0])
        writer.writeheader()
        writer.writerows(rows)
    print(args.cohort, len(rows), "rows", sha256(args.output))


if __name__ == "__main__":
    main()
