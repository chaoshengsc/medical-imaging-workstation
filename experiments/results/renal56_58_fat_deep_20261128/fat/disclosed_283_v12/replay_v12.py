"""Replay v11 and v12 on disclosed data only. C3 functional and abdominal volume checks."""

import argparse
import csv
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import nibabel as nib
import numpy as np
from scipy import ndimage

from experiments.real_reference_validation.holdout.c3_pair import inspect_pair
from experiments.results.renal56_58_fat_deep_20261128.fat.replay_joint import cohort, score_region
from experiments.results.renal56_58_fat_deep_20261128.holdout.fat_depth5mm import distance
from experiments.results.renal_mass_fat_refine_20261128.fat_dev.replay_v10 import (
    load_module,
    selected_model,
)


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def disclosed_cases(cache):
    cases = list(cohort(cache))
    root = cache / "renal56_58_fat_deep_20261128/holdout"
    for folder in (root, root / "fat_second_from277"):
        manifest = json.loads((folder / "c3/selection.json").read_text())
        for record in manifest["attempts"]:
            if record["accepted"]:
                subject = record["public_subject"]
                assert 272 <= subject <= 283
                cases.append((subject, "post_disclosure10", folder / "c3" / record["case"]))
    assert len(cases) == len({x[0] for x in cases}) == 55
    return cases


def c3(cache, old, new):
    rows = []
    for subject, group, folder in disclosed_cases(cache):
        _, src, ref, tag, sp, error, tag_error = inspect_pair(folder)
        assert error < 0.001 and tag_error < 0.06 and np.array_equal(ref, tag == 5)
        hu = src.volume[0]
        valid = old._valid_hu_samples(hu, src.datasets[0])
        a, b = [m.fat_mask(src, soft_tissue_only=True)[0] != 0 for m in (old, new)]
        if group == "post_disclosure10":
            file = folder.parent.parent / "fat_predictions_frozen" / f"{subject}.npz"
            with np.load(file, allow_pickle=False) as result:
                np.testing.assert_array_equal(a, result["soft"])
                np.testing.assert_array_equal(src.affine, result["source_affine"])
                assert sha256(folder / "image.dcm") == str(result["image_sha256"])
        for lower, upper in [(-190, -40), (-220, -30)]:
            np.testing.assert_array_equal(
                old.fat_mask(src, lower, upper, soft_tissue_only=True),
                new.fat_mask(src, lower, upper, soft_tissue_only=True),
            )
        np.testing.assert_array_equal(old.fat_mask(src), new.fat_mask(src))
        deep = ndimage.distance_transform_edt(~(valid & (hu < -600)), sampling=sp) > 1.5
        far = ndimage.distance_transform_edt(~ref, sampling=sp) > 3
        inside = valid & (distance(hu, valid, sp) >= 5)
        scopes = dict(
            all=np.ones_like(valid),
            deep=deep,
            far_deep=deep & far,
            internal5_deep=deep & inside,
            far_internal5_deep=deep & far & inside,
        )
        for scope, region in scopes.items():
            rows.append(
                dict(
                    public_subject=subject,
                    group=group,
                    region=scope,
                    pixel_area_mm2=float(sp.prod()),
                    corner_mm=error,
                    tag_corner_mm=tag_error,
                    **score_region(ref, a, b, region),
                )
            )
    return rows


def saros(cache, old, new):
    sys.path.insert(0, "experiments/real_reference_validation")
    import saros_subcutaneous

    folder = cache / "real_reference_followup_20261128/saros"
    rows = []
    for index, item in enumerate(
        json.loads((folder / "preregistration.json").read_text())["cases"], 1
    ):
        study = folder / item["id"]
        ref = np.asanyarray(nib.load(study / "body-regions.nii.gz").dataobj).T
        planes = np.flatnonzero(np.any(ref == 3, axis=(1, 2)))
        # v11 was slice-independent; the new entrypoint receives the entire original acquired stack.
        models = [
            selected_model(old, planes),
            SimpleNamespace(fat_mask=lambda src: new.fat_mask(src, soft_tissue_only=True)),
        ]
        for row in saros_subcutaneous.score_case(study, item, models):
            row.update(case=f"SAROS-{index}", candidate_input_slices=len(ref))
            rows.append(row)
    assert len(rows) == 45
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scope", choices=("c3", "saros"))
    for key in ("cache", "baseline", "candidate", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    assert (
        sha256(args.baseline) == "a17195caf7226b5eb5827d37b6ab2bf3680f454561f4f74410922911e4b2f273"
    )
    assert (
        sha256(args.candidate) == "04fc5c0afd6a9511eca409d3272b828bbf09bd4fe1dd61b32268526a845e3410"
    )
    old = load_module(args.baseline, "frozen_v11")
    new = load_module(args.candidate, "frozen_v12")
    rows = (c3 if args.scope == "c3" else saros)(args.cache, old, new)
    with args.output.open("x", newline="") as file:
        writer = csv.DictWriter(file, rows[0])
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
