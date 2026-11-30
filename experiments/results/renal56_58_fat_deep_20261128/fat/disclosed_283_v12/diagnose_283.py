"""Reproduce the disclosed C3 case 283 error anatomy using the original DICOM, TAG and frozen mask."""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
from scipy import ndimage

from experiments.real_reference_validation.holdout.c3_pair import inspect_pair
from experiments.results.renal56_58_fat_deep_20261128.holdout.fat_depth5mm import distance
from workstation_ui.object_masks import _valid_hu_samples


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "cache", type=Path, help="The pre-existing 277–283 disclosed holdout directory"
    )
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    manifest = json.loads((args.cache / "c3/selection.json").read_text())
    selected = [x for x in manifest["attempts"] if x["public_subject"] == 283 and x["accepted"]]
    assert len(selected) == 1
    case = args.cache / "c3" / selected[0]["case"]
    _, src, gt, tag, spacing, error, tag_error = inspect_pair(case)
    assert error < 0.001 and tag_error < 0.06 and np.array_equal(gt, tag == 5)
    digests = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in (case / name for name in ("image.dcm", "ref.nii.gz", "ref.tag"))
    }
    with np.load(args.cache / "fat_predictions_frozen/283.npz", allow_pickle=False) as data:
        assert str(data["image_sha256"]) == digests["image.dcm"]
        np.testing.assert_array_equal(src.affine, data["source_affine"])
        pred = data["soft"]
    hu = src.volume[0]
    ds = src.datasets[0]
    valid = _valid_hu_samples(hu, ds)
    deep = ndimage.distance_transform_edt(~(valid & (hu < -600)), sampling=spacing) > 1.5
    surface = distance(hu, valid, spacing)
    manual_distance = ndimage.distance_transform_edt(~gt, sampling=spacing)
    false = pred & ~gt & deep
    true = pred & gt & deep
    labels, _ = ndimage.label(valid & (hu > -500), structure=np.ones((3, 3), bool))
    objects = np.bincount(labels[false], minlength=labels.max() + 1)
    component = labels == np.argmax(objects[1:]) + 1
    sizes = np.bincount(labels.ravel())
    main_body = labels == np.argmax(sizes[1:]) + 1
    assert not (component & main_body).any()
    pad = false & component
    remainder = false & ~component
    body_distance = ndimage.distance_transform_edt(~main_body, sampling=spacing)
    components, _ = ndimage.label(false, structure=np.ones((3, 3), bool))
    groups = np.bincount(components.ravel())[1:]
    sorted_ids = np.argsort(groups)[::-1][:3] + 1
    major = []
    for i in sorted_ids:
        region = components == i
        coords = np.argwhere(region)
        major.append(
            dict(
                pixels=int(region.sum()),
                row_col_min=coords.min(0).tolist(),
                row_col_max=coords.max(0).tolist(),
                median_manual_distance_mm=float(np.median(manual_distance[region])),
                median_external_distance_mm=float(np.median(surface[region])),
            )
        )
    stats = dict(
        public_subject=283,
        image_shape=list(hu.shape),
        native_spacing_yx_mm=spacing.tolist(),
        hu_slope=float(ds.RescaleSlope),
        hu_intercept=float(ds.RescaleIntercept),
        image_reference_corner_error_mm=error,
        tag_reference_corner_error_mm=tag_error,
        nifti_tag_equal=True,
        source_digests=digests,
        deep_tp=int(true.sum()),
        deep_fp=int(false.sum()),
        deep_fp_inside_tag0=int((false & (tag == 0)).sum()),
        deep_fp_inside_tag1=int((false & (tag == 1)).sum()),
        deep_fp_external_distance_ge5=int((false & (surface >= 5)).sum()),
        component_min_body_gap_mm=float(body_distance[component].min()),
        component_reference_fat=int((component & gt).sum()),
        component_pixels=int(component.sum()),
        component_minmax_hu=[float(hu[component].min()), float(hu[component].max())],
        component_all_fp=int((component & ~gt & pred).sum()),
        component_deep_fp=int(pad.sum()),
        component_deep_far_gt=int((pad & (manual_distance > 3)).sum()),
        component_deep_external_distance_ge5=int((pad & (surface >= 5)).sum()),
        component_deep_hu_q10_q50_q90=np.percentile(hu[pad], [10, 50, 90]).tolist(),
        manual_deep_hu_q10_q50_q90=np.percentile(hu[true], [10, 50, 90]).tolist(),
        component_deep_fp_shares_exact_integer_hu_with_manual_tp=int(
            np.isin(hu[pad], np.unique(hu[true])).sum()
        ),
        component_HU_68={
            "reference_outside": int((pad & (hu == -68)).sum()),
            "manual_true": int((true & (hu == -68)).sum()),
        },
        remaining_deep_fp_by_manual_distance={
            "le1mm": int((remainder & (manual_distance <= 1)).sum()),
            "gt1_le3mm": int((remainder & (manual_distance > 1) & (manual_distance <= 3)).sum()),
            "gt3mm": int((remainder & (manual_distance > 3)).sum()),
        },
        top_three_deep_components=major,
        limitations=[
            "The data provide no tissue-type label for TAG 0; material identity is unverified.",
            "The measurement of distance to external air includes the outer surface of detached objects.",
        ],
    )
    with args.output.open("x") as output:
        json.dump(stats, output, indent=2, allow_nan=False)
        output.write("\n")


if __name__ == "__main__":
    main()
