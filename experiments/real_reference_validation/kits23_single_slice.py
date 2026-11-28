"""Measure MUI's unchanged slice propagation against the KiTS23 whole-kidney reference.

Run from the repository root with PYTHONPATH=. and the existing dicom_gui interpreter.
Inputs are the first three public cases and their original NIfTI files. No UI, model,
cropping, interpolation, feedback from other slices, or postprocessing of predictions.
"""

import argparse
import csv
import hashlib
import inspect
import json
import sys
from pathlib import Path

import nibabel as nib
import numpy as np
from nibabel import orientations as orient
from scipy import ndimage

from workstation_ui.object_masks import propagate_seed

CASES = ("case_00000", "case_00001", "case_00002")
# These trace locations describe only the baseline method. Scores can still be
# recomputed for another implementation without attributing its stops to these rules.
BASELINE_TRACE = hashlib.sha256(inspect.getsource(propagate_seed).encode()).hexdigest() == (
    "8427a18f0416a71a557ea8cfd125eb2480480594f050aa2d5bedfac7efd28856"
)
STOP_LINES = {
    136: "occupied_slice",
    148: "no_matching_component",
    158: "overlap_size_or_competing_components",
    161: "component_touches_search_window",
    176: "unexpected_physical_shift",
}


def native_lps(image):
    start = orient.io_orientation(image.affine)
    target = orient.axcodes2ornt(("L", "P", "S"))
    transform = orient.ornt_transform(start, target)
    affine = np.diag((-1, -1, 1, 1)) @ image.affine @ orient.inv_ornt_aff(transform, image.shape)
    data = orient.apply_orientation(np.asanyarray(image.dataobj), transform)
    np.testing.assert_allclose(affine[:3, :3], np.diag(np.diag(affine)[:3]), atol=1e-4)
    assert np.all(np.diag(affine)[:3] > 0)
    return data.transpose(2, 1, 0), affine


def split_reference(labels):
    # Place the separator in an entirely unlabelled gap between the kidneys. No
    # labelled voxel is discarded. X increases toward patient left in this array.
    counts = np.count_nonzero(labels, axis=(0, 1))
    occupied = np.flatnonzero(counts)
    gaps = np.flatnonzero(np.diff(occupied) > 1)
    splits = []
    for gap in gaps:
        edge = int((occupied[gap] + occupied[gap + 1]) // 2)
        if 0.1 < counts[:edge].sum() / counts.sum() < 0.9:
            splits.append(edge)
    if len(splits) != 1:
        raise ValueError(f"No unique sagittal gap between kidneys: {splits}")
    return splits[0]


def trace_stops(volume, seed, index, affine):
    if not BASELINE_TRACE:
        reasons = {direction: ("untraced_version", None) for direction in (-1, 1)}
        return propagate_seed(volume, seed, index, affine=affine), reasons
    reasons = {}

    def trace(frame, event, arg):
        if frame.f_code is not propagate_seed.__code__:
            return None
        baseline_line = frame.f_lineno - frame.f_code.co_firstlineno + 107
        if event == "line" and baseline_line in STOP_LINES:
            local = frame.f_locals
            reason = STOP_LINES[baseline_line]
            ratio = None
            if baseline_line == 158:
                area, previous, overlap = local["area"], int(local["prev"].sum()), local["overlap"]
                ratio = area / previous
                blockers = []
                if overlap < 0.4 * min(area, previous):
                    blockers.append("low_overlap")
                if ratio < 0.2 or ratio > 2.25:
                    blockers.append("area_ratio")
                if np.count_nonzero(local["hits"][1:] >= 0.3 * overlap) > 1:
                    blockers.append("competing_components")
                assert blockers
                reason = "+".join(blockers)
            reasons[int(local["direction"])] = (reason, ratio)
        return trace

    old = sys.gettrace()
    sys.settrace(trace)
    try:
        result = propagate_seed(volume, seed, index, affine=affine)
    finally:
        sys.settrace(old)
    return result, reasons


def evaluate_case(root, case, *, tracker=trace_stops):
    img = nib.load(root / case / "imaging.nii.gz")
    ref = nib.load(root / case / "segmentation.nii.gz")
    if img.shape != ref.shape:
        raise ValueError("Shapes differ")
    np.testing.assert_allclose(img.affine, ref.affine, rtol=0, atol=1e-5)
    ct, affine = native_lps(img)
    labels, reference_affine = native_lps(ref)
    np.testing.assert_allclose(affine, reference_affine, rtol=0, atol=1e-5)
    assert set(np.unique(labels)) <= {0, 1, 2, 3}
    assert ct.min() < -500 and ct.max() > 100
    split = split_reference(labels)
    results = []
    for side, sx, opp in (
        ("right", slice(None, split), slice(split, None)),
        ("left", slice(split, None), slice(None, split)),
    ):
        gt = labels[:, :, sx] > 0
        per_layer = np.count_nonzero(gt, axis=(1, 2))
        occupied = np.flatnonzero(per_layer)
        for fraction in (0.50, 0.25, 0.75):
            z = int(occupied[round((len(occupied) - 1) * fraction)])
            components, _ = ndimage.label(gt[z])
            areas = np.bincount(components.ravel())[1:]
            seed = np.zeros(ct.shape, np.uint8)
            seed[z, :, sx] = (components == (1 + np.argmax(areas))).astype(np.uint8) * 255
            pred, stops = tracker(ct, seed, z, affine)
            assert np.array_equal(pred[z], seed[z])
            seed_count = int(np.count_nonzero(seed[z]))
            del seed
            pred_counts = np.count_nonzero(pred, axis=(1, 2))
            overlap = np.count_nonzero((pred[:, :, sx] != 0) & gt, axis=(1, 2))
            contralateral = np.count_nonzero((pred[:, :, opp] != 0) & (labels[:, :, opp] > 0))
            total_gt, total_pred, tp = (int(a.sum()) for a in (per_layer, pred_counts, overlap))
            new_pred = total_pred - seed_count
            new_gt = total_gt - int(per_layer[z])
            new_tp = tp - int(overlap[z])
            fg = np.flatnonzero(pred_counts)
            missed = int(np.count_nonzero((per_layer > 0) & (overlap == 0)))
            outside_layers = int(np.count_nonzero((per_layer == 0) & (pred_counts > 0)))
            results.append(
                dict(
                    case=case,
                    side=side,
                    seed_fraction=fraction,
                    seed_lps_s_mm=float(affine[2, 3] + z * affine[2, 2]),
                    seed_slice_1based=z + 1,
                    seed_voxels=seed_count,
                    seed_reference_voxels=int(per_layer[z]),
                    reference_layers=len(occupied),
                    hit_layers=len(occupied) - missed,
                    missed_layers=missed,
                    reference_first=int(occupied[0] + 1),
                    reference_last=int(occupied[-1] + 1),
                    pred_first=int(fg[0] + 1),
                    pred_last=int(fg[-1] + 1),
                    extra_layers=outside_layers,
                    nonseed_tp=new_tp,
                    nonseed_fp=new_pred - new_tp,
                    nonseed_fn=new_gt - new_tp,
                    nonseed_dice=2 * new_tp / (new_gt + new_pred),
                    nonseed_recall=new_tp / new_gt,
                    all_dice=2 * tp / (total_gt + total_pred),
                    opposite_kidney_voxels=int(contralateral),
                    stop_inferior=stops.get(-1, ("volume_end", None))[0],
                    stop_superior=stops.get(1, ("volume_end", None))[0],
                    inferior_candidate_ratio=stops.get(-1, (None, None))[1],
                    superior_candidate_ratio=stops.get(1, (None, None))[1],
                    all_reference_layers_hit=(missed == 0 and outside_layers == 0),
                )
            )
            del pred
    geometry = dict(
        case=case,
        raw_shape=img.shape,
        raw_axes=nib.aff2axcodes(img.affine),
        shape_zyx=ct.shape,
        affine_lps=affine.tolist(),
        separator_x=split,
        qform_code=int(img.header["qform_code"]),
        sform_code=int(img.header["sform_code"]),
        reference_qform_code=int(ref.header["qform_code"]),
        reference_sform_code=int(ref.header["sform_code"]),
    )
    return results, geometry


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("cache", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    rows, geometries = [], []
    for case in CASES:
        records, geometry = evaluate_case(args.cache, case)
        rows.extend(records)
        geometries.append(geometry)
        for row in records:
            if row["seed_fraction"] == 0.5:
                print(
                    case,
                    row["side"],
                    row["hit_layers"],
                    "/",
                    row["reference_layers"],
                    "nonseed Dice",
                    round(row["nonseed_dice"], 5),
                    row["stop_inferior"],
                    row["stop_superior"],
                    flush=True,
                )
    with (args.output / "kidney.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, rows[0])
        writer.writeheader()
        writer.writerows(rows)
    (args.output / "kidney_geometry.json").write_text(
        json.dumps(geometries, indent=2), encoding="utf-8"
    )
