"""Source-grid binary metrics for the one-case KCL VS-Seg feasibility run.

This module does not load images, labels, or model outputs. Callers must pass
two already aligned z-y-x masks and their LPS voxel-to-patient affines.
"""

from __future__ import annotations

import numpy as np
from scipy import ndimage
from scipy.spatial import cKDTree

_GRID_AFFINE_ATOL_MM = 1e-5
_CONNECTIVITY_26 = ndimage.generate_binary_structure(3, 3)
_SURFACE_CONNECTIVITY_6 = ndimage.generate_binary_structure(3, 1)


def _binary_mask(value, name):
    mask = np.asarray(value)
    if mask.ndim != 3 or mask.dtype.kind not in "biuf":
        raise ValueError(f"{name} must be a numeric 3D z-y-x mask")
    if not np.all(np.isfinite(mask)) or not np.all((mask == 0) | (mask == 1)):
        raise ValueError(f"{name} must contain only finite binary values")
    return mask.astype(bool, copy=False)


def _patient_affine(value, name):
    affine = np.asarray(value, dtype=np.float64)
    if (affine.shape != (4, 4) or not np.all(np.isfinite(affine))
            or not np.allclose(affine[3], (0.0, 0.0, 0.0, 1.0),
                               rtol=0.0, atol=1e-10)
            or abs(float(np.linalg.det(affine[:3, :3]))) <= 1e-12):
        raise ValueError(f"{name} must be a finite invertible voxel-xyz to LPS affine")
    return affine


def _component_labels(mask):
    labels, count = ndimage.label(mask, structure=_CONNECTIVITY_26)
    return labels, int(count)


def _surface_points_lps(surface, affine_lps):
    # NumPy masks are z-y-x; DICOM/NIfTI voxel affines consume x-y-z indices.
    ijk_xyz = np.argwhere(surface)[:, ::-1].astype(np.float64, copy=False)
    return ijk_xyz @ affine_lps[:3, :3].T + affine_lps[:3, 3]


def _pooled_surface_hd95_mm(prediction, reference, affine_lps):
    structure = _SURFACE_CONNECTIVITY_6
    prediction_surface = prediction & ~ndimage.binary_erosion(
        prediction, structure=structure, border_value=0)
    reference_surface = reference & ~ndimage.binary_erosion(
        reference, structure=structure, border_value=0)
    pred_points = _surface_points_lps(prediction_surface, affine_lps)
    ref_points = _surface_points_lps(reference_surface, affine_lps)
    pred_to_ref = cKDTree(ref_points).query(pred_points, k=1, workers=1)[0]
    ref_to_pred = cKDTree(pred_points).query(ref_points, k=1, workers=1)[0]
    pooled = np.concatenate((pred_to_ref, ref_to_pred))
    return float(np.percentile(pooled, 95, method="linear"))


def compute_binary_segmentation_metrics(
        prediction_zyx, reference_zyx, *, prediction_affine_lps,
        reference_affine_lps):
    """Compare masks on one exact source grid; never silently resamples.

    Dice uses voxel counts. hd95_mm is the linear 95th percentile of the
    pooled bidirectional nearest-neighbour distances between 6-connected
    boundary voxels after mapping voxel centers through the LPS affines.
    Component counts use 26-connectivity and are descriptive; they are not a
    substitute for a lesion-level detection metric.

    Empty-mask conventions: Dice is 1 when both masks are empty and 0 when
    exactly one is empty; HD95 is null with an explicit distance_status.
    """
    prediction = _binary_mask(prediction_zyx, "prediction_zyx")
    reference = _binary_mask(reference_zyx, "reference_zyx")
    if prediction.shape != reference.shape:
        raise ValueError("prediction and reference must have identical source-grid shapes")

    prediction_affine = _patient_affine(prediction_affine_lps, "prediction_affine_lps")
    reference_affine = _patient_affine(reference_affine_lps, "reference_affine_lps")
    if not np.allclose(prediction_affine, reference_affine,
                       rtol=0.0, atol=_GRID_AFFINE_ATOL_MM):
        raise ValueError("prediction and reference affines do not identify the same source grid")

    prediction_count = int(np.count_nonzero(prediction))
    reference_count = int(np.count_nonzero(reference))
    intersection = int(np.count_nonzero(prediction & reference))
    denominator = prediction_count + reference_count
    dice = (2.0 * intersection / denominator) if denominator else 1.0

    prediction_labels, prediction_components = _component_labels(prediction)
    reference_labels, reference_components = _component_labels(reference)
    overlapping_prediction_ids = np.unique(prediction_labels[reference])
    overlapping_prediction_ids = overlapping_prediction_ids[overlapping_prediction_ids != 0]
    overlapping_reference_ids = np.unique(reference_labels[prediction])
    overlapping_reference_ids = overlapping_reference_ids[overlapping_reference_ids != 0]

    if prediction_count and reference_count:
        hd95_mm = _pooled_surface_hd95_mm(prediction, reference, prediction_affine)
        distance_status = "defined"
    elif not prediction_count and not reference_count:
        hd95_mm = None
        distance_status = "both_empty"
    else:
        hd95_mm = None
        distance_status = "one_empty"

    return {
        "metric_version": 1,
        "grid_shape_zyx": [int(size) for size in prediction.shape],
        "grid_affine_atol_mm": _GRID_AFFINE_ATOL_MM,
        "dice": float(dice),
        "hd95_mm": hd95_mm,
        "distance_status": distance_status,
        "prediction_voxels": prediction_count,
        "reference_voxels": reference_count,
        "intersection_voxels": intersection,
        "mask_overlap_detected": bool(intersection > 0),
        "prediction_components_26": prediction_components,
        "prediction_components_overlapping_reference_26": int(
            overlapping_prediction_ids.size),
        "prediction_false_positive_components_26": int(
            prediction_components - overlapping_prediction_ids.size),
        "reference_components_26": reference_components,
        "reference_components_overlapping_prediction_26": int(
            overlapping_reference_ids.size),
        "reference_components_not_overlapping_prediction_26": int(
            reference_components - overlapping_reference_ids.size),
    }


__all__ = ["compute_binary_segmentation_metrics"]
