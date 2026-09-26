"""Synthetic, CPU-only geometry probe of a hash-pinned Raidionics source subset.

No backend import, model, patient data, or network is used. Exit 2 means a selected
case fails the source-grid oracle, including deliberately injected negative cases.
The all-case suite succeeds only if ordinary cases pass and negatives are rejected.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import itertools
import json
import logging
import time
import traceback
from copy import deepcopy
from pathlib import Path
from typing import Union

import nibabel as nib
import numpy as np
import scipy
import skimage
from nibabel.processing import resample_from_to, resample_to_output
from scipy.ndimage import binary_fill_holes, label, zoom
from skimage.measure import regionprops

SOURCE_SHA = "18670d7909898b78879e31cd75c963bf5dd879e3"
SOURCE_FILES = {
    "raidionicsseg/PreProcessing/brain_clipping.py": "3beef0fe5da96686068499e1157a24f0d5e2b4cadff8e3d35ad8cb4bcd6b6dcf",
    "raidionicsseg/Inference/predictions_reconstruction.py": "4f278e942b2fd7bebad23159dd71cd09ede76f10551d5a8df640cc00b6572f83",
    "raidionicsseg/Utils/volume_utilities.py": "cebcd374735829f78414f5535be56f3acb3933a1f9f9186ff46fcec359849fe1",
    "raidionicsseg/Utils/resample_or_resize.py": "74c2d0fc6adadd47d98b2b9a4b22593920c09e29283ee8bc78d75549c9e4a84b",
}
ALLOWLIST = {
    "raidionicsseg/PreProcessing/brain_clipping.py": ("crop_background_minimum",),
    "raidionicsseg/Inference/predictions_reconstruction.py": ("__resample_predictions",),
    "raidionicsseg/Utils/volume_utilities.py": ("ensure_orthonormal_direction",),
    "raidionicsseg/Utils/resample_or_resize.py": ("BaseResizer", "CPUResizer"),
}
SHAPE = (32, 37, 29)
BBOX = [3, 4, 2, 27, 30, 25]
MARKERS = (
    (slice(7, 10), slice(8, 11), slice(6, 9)),
    (slice(16, 20), slice(12, 16), slice(10, 14)),
    (slice(11, 16), slice(22, 27), slice(17, 22)),
)
AFFINE_ATOL_MM = 1e-5
THRESHOLD = 0.5
CASES = (
    "exact_crop",
    "exact_swap",
    "anisotropic",
    "axis_flip",
    "axis_permutation",
    "oblique",
    "resize_roundtrip",
    "shear_affine_only",
    "lost_crop_offset",
    "wrong_axis",
)
NEGATIVES = {"shear_affine_only", "lost_crop_offset", "wrong_axis"}


def validate_node(node: ast.AST) -> None:
    """Reject side-effect capabilities even before compiling the selected nodes."""
    forbidden_names = {
        "open",
        "exec",
        "eval",
        "compile",
        "__import__",
        "globals",
        "locals",
        "getattr",
        "setattr",
        "delattr",
        "breakpoint",
    }
    for item in ast.walk(node):
        if isinstance(
            item, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal, ast.AsyncFunctionDef)
        ):
            raise ValueError("AST capability outside geometry allowlist")
        if (
            isinstance(item, ast.Call)
            and isinstance(item.func, ast.Name)
            and item.func.id == "input"
        ):
            raise ValueError("AST forbidden capability: input call")
        if isinstance(item, ast.Name) and item.id in forbidden_names:
            raise ValueError("AST forbidden capability: " + item.id)
        if isinstance(item, ast.Attribute) and item.attr.startswith("__"):
            raise ValueError("AST dunder attribute outside allowlist")
        if isinstance(item, (ast.FunctionDef, ast.ClassDef)) and item.decorator_list:
            raise ValueError("AST decorators outside allowlist")


def load_functions(source_root: Path) -> tuple[dict, list[dict]]:
    """Execute only named AST definitions after matching hardcoded file digests."""
    manifest = json.loads((source_root / "source_manifest.json").read_text())
    if manifest.get("commit") != SOURCE_SHA:
        raise ValueError("source manifest commit mismatch")
    manifest_hashes = {item["path"]: item["sha256"] for item in manifest["files"]}
    namespace = dict(
        nib=nib,
        np=np,
        logging=logging,
        binary_fill_holes=binary_fill_holes,
        regionprops=regionprops,
        Union=Union,
        List=list,
        Tuple=tuple,
        deepcopy=deepcopy,
        time=time,
        traceback=traceback,
        resample_from_to=resample_from_to,
        zoom=zoom,
    )
    evidence = []
    for relative, names in ALLOWLIST.items():
        path = source_root / relative
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != SOURCE_FILES[relative] or manifest_hashes.get(relative) != digest:
            raise ValueError("pinned source hash mismatch: " + relative)
        source = raw.decode()
        tree = ast.parse(source, filename=str(path))
        selected = []
        for name in names:
            nodes = [
                node
                for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name == name
            ]
            if len(nodes) != 1:
                raise ValueError("missing or duplicate allowlisted definition: " + name)
            node = nodes[0]
            validate_node(node)
            selected.append(node)
            segment = ast.get_source_segment(source, node)
            evidence.append(
                {
                    "path": str(path),
                    "definition": name,
                    "file_sha256": digest,
                    "executed_definition_sha256": hashlib.sha256(segment.encode()).hexdigest(),
                }
            )
        # Imports and every other module-level statement are discarded.
        exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), namespace)
    # Explicit CPU-only reconstruction of get_resizer's else branch. The original
    # dispatcher has a torch import branch and is deliberately not extracted.
    namespace["resize_dispatch_events"] = []

    def cpu_dispatch(type, target_shape, order):
        if type != "cpu":
            raise ValueError("only CPU geometry is authorized")
        namespace["resize_dispatch_events"].append(
            {"target_shape": list(target_shape), "order": order}
        )
        return namespace["CPUResizer"](target_shape=target_shape, order=order)

    namespace["get_resizer"] = cpu_dispatch
    return namespace, evidence


def phantom() -> tuple[np.ndarray, np.ndarray]:
    intensity = np.zeros(SHAPE, dtype=np.float32)
    intensity[3:27, 4:30, 2:25] = 10.0
    markers = np.zeros(SHAPE, dtype=np.uint8)
    for index, region in enumerate(MARKERS, 1):
        markers[region] = index
        intensity[region] = 20.0
    return intensity, markers


def affine_for(case: str) -> np.ndarray:
    affine = np.eye(4)
    affine[:3, 3] = (41.0, -73.0, 19.0)
    spacing = (1.4, 1.8, 2.2)
    if case in ("exact_crop", "exact_swap", "lost_crop_offset", "wrong_axis"):
        spacing = (1.0, 1.0, 1.0)
    matrix = np.diag(spacing)
    if case == "axis_flip":
        matrix[:, 0] *= -1
    elif case == "axis_permutation":
        matrix = matrix[:, [2, 0, 1]]
    elif case == "oblique":
        a, b = np.deg2rad((23.0, -17.0))
        rz = np.array([[np.cos(a), -np.sin(a), 0], [np.sin(a), np.cos(a), 0], [0, 0, 1]])
        ry = np.array([[np.cos(b), 0, np.sin(b)], [0, 1, 0], [-np.sin(b), 0, np.cos(b)]])
        matrix = rz @ ry @ matrix
    elif case == "shear_affine_only":
        matrix[0, 1] = 0.55
    affine[:3, :3] = matrix
    return affine


def grid_oracle(
    expected_markers: np.ndarray,
    source_affine: np.ndarray,
    actual_mask: np.ndarray,
    actual_affine: np.ndarray,
    *,
    exact: bool,
) -> dict:
    """Independent source-index/world-space oracle; never uses crop/resample functions."""
    errors = []
    affine_delta = float(np.max(np.abs(actual_affine - source_affine)))
    if actual_mask.shape != expected_markers.shape:
        errors.append("source_shape_mismatch")
    if not np.allclose(actual_affine, source_affine, atol=AFFINE_ATOL_MM, rtol=0):
        errors.append("source_affine_mismatch")
    spacing = np.linalg.norm(source_affine[:3, :3], axis=0)
    tolerance = 0.0 if exact else float(0.5 * np.linalg.norm(spacing) + np.sqrt(3) / 2)
    expected_centroids = [np.argwhere(expected_markers == i).mean(axis=0) for i in (1, 2, 3)]
    expected_world = [source_affine[:3, :3] @ p + source_affine[:3, 3] for p in expected_centroids]
    components, count = label(actual_mask)
    landmarks = []
    if count != 3:
        errors.append("marker_lost_or_merged_or_fragmented")
    else:
        observed = [np.argwhere(components == i).mean(axis=0) for i in (1, 2, 3)]
        world = [actual_affine[:3, :3] @ p + actual_affine[:3, 3] for p in observed]
        assignment = min(
            itertools.permutations(range(3)),
            key=lambda perm: sum(
                np.linalg.norm(world[perm[i]] - expected_world[i]) for i in range(3)
            ),
        )
        for i, match in enumerate(assignment):
            error = float(np.linalg.norm(world[match] - expected_world[i]))
            landmarks.append(
                {
                    "marker": i + 1,
                    "source_voxel_centroid": expected_centroids[i].tolist(),
                    "expected_world_mm": expected_world[i].tolist(),
                    "observed_voxel_centroid": observed[match].tolist(),
                    "observed_world_mm": world[match].tolist(),
                    "world_error_mm": error,
                    "observed_voxel_count": int(np.sum(components == match + 1)),
                }
            )
            if error > tolerance + 1e-8:
                errors.append(f"marker_{i + 1}_world_position_or_axis_mismatch")
    voxel_equal = bool(np.array_equal(actual_mask, expected_markers > 0))
    if exact and not voxel_equal:
        errors.append("exact_voxel_mismatch")
    return {
        "accepted": not errors,
        "checker_exit_status": 0 if not errors else 2,
        "errors": errors,
        "source_shape": list(expected_markers.shape),
        "final_shape": list(actual_mask.shape),
        "source_affine": source_affine.tolist(),
        "final_affine": actual_affine.tolist(),
        "affine_max_abs_delta_mm": affine_delta,
        "affine_atol_mm": AFFINE_ATOL_MM,
        "landmark_tolerance_mm": tolerance,
        "component_count": int(count),
        "voxel_exact_equal": voxel_equal,
        "landmarks": landmarks,
    }


def run_case(case: str, functions: dict, evidence: list[dict]) -> dict:
    functions["resize_dispatch_events"].clear()
    intensity, markers = phantom()
    affine = affine_for(case)
    original = nib.Nifti1Image(intensity, affine)
    fg, bbox = functions["crop_background_minimum"](original)
    if list(bbox) != BBOX or sum(v != 0 for v in bbox[:3]) < 2:
        raise ValueError("automatic crop differs from independent phantom bbox")
    slices = tuple(slice(bbox[i], bbox[i + 3]) for i in range(3))
    exact = case in {
        "exact_crop",
        "exact_swap",
        "shear_affine_only",
        "lost_crop_offset",
        "wrong_axis",
    }
    resampled = fg if exact else resample_to_output(fg, (1.0, 1.0, 1.0), order=1)
    # Synthetic foreground probabilities follow the same crop/resample coordinates
    # as intensity; their expected positions come only from the source oracle.
    mask_nib = nib.Nifti1Image((markers[slices] > 0).astype(np.float32), fg.affine)
    probability = (
        mask_nib.get_fdata()
        if exact
        else resample_from_to(mask_nib, resampled, order=1).get_fdata()
    ).astype(np.float32)
    predictions = np.stack((1.0 - probability, probability), axis=-1)
    resize_executed = case == "resize_roundtrip"
    if resize_executed:
        # Small stand-in for the model-grid probabilities; no 160^3 model run.
        smaller = tuple(max(8, v - 3) for v in resampled.shape)
        predictions = functions["CPUResizer"](order=1).resize(predictions, smaller)
    swap = case == "exact_swap"
    if swap:
        predictions = np.transpose(predictions, (1, 0, 2, 3))
    if case == "wrong_axis":
        predictions = predictions[:, ::-1, :, :].copy()
    final = functions["__resample_predictions"](
        predictions, 2, bbox, original, fg, resampled, "thresholding", "resample_first", swap, "cpu"
    )
    final_mask = (final[..., 1] >= THRESHOLD).astype(np.uint8)
    if case == "lost_crop_offset":
        # A shape-preserving known-bad inverse: put cropped predictions at index 0.
        broken = np.zeros(SHAPE, dtype=np.uint8)
        broken[tuple(slice(0, v) for v in fg.shape)] = final_mask[slices]
        final_mask = broken
    before = nib.Nifti1Image(final_mask, original.affine)
    after = functions["ensure_orthonormal_direction"](before)
    report = grid_oracle(markers, affine, after.get_fdata() > 0, after.affine, exact=exact)
    report.update(
        {
            "case": case,
            "expected_failure": case in NEGATIVES,
            "source_functions": evidence,
            "crop_bbox": list(bbox),
            "cropped_shape": list(fg.shape),
            "resampled_shape": list(resampled.shape),
            "prediction_shape": list(predictions.shape),
            "interpolation_order": None if exact else 1,
            "threshold": THRESHOLD,
            "foreground_channel": 1,
            "reconstruction_method": "thresholding",
            "reconstruction_order": "resample_first",
            "swap_input": swap,
            "synthetic_model_grid_resize": resize_executed,
            "official_inverse_resize_calls": list(functions["resize_dispatch_events"]),
            "official_inverse_resize_call_count": len(functions["resize_dispatch_events"]),
            "final_probability_max_abs_delta": float(np.max(np.abs(final[..., 1] - (markers > 0)))),
            "final_foreground_probability_mass": float(np.sum(final[..., 1])),
            "orthonormalization_voxels_unchanged": bool(
                np.array_equal(before.get_fdata(), after.get_fdata())
            ),
            "orthonormalization_affine_delta": float(np.max(np.abs(before.affine - after.affine))),
            "crop_affine_keeps_original_origin": bool(np.array_equal(fg.affine, original.affine)),
            "interpolation_boundary_voxel_delta": int(np.sum(final_mask != (markers > 0))),
        }
    )
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--case", choices=CASES)
    args = parser.parse_args(argv)
    try:
        functions, evidence = load_functions(args.source_root.resolve())
        reports = [
            run_case(case, functions, evidence) for case in ([args.case] if args.case else CASES)
        ]
        success = all(r["accepted"] != r["expected_failure"] for r in reports)
        status = reports[0]["checker_exit_status"] if args.case else (0 if success else 2)
        output = {
            "source_commit": SOURCE_SHA,
            "suite_expectations_met": success,
            "exit_status": status,
            "scope": "synthetic source-grid geometry subset; no full backend/model/DICOM/clinical PASS",
            "executed": [
                "AST crop_background_minimum",
                "nibabel 1mm order1 resample (non-exact cases)",
                "AST __resample_predictions including bbox refill",
                "AST ensure_orthonormal_direction",
                "AST CPUResizer when inverse dispatcher is called; calls recorded per case",
            ],
            "reconstructed": [
                "CPU-only get_resizer else branch",
                "synthetic foreground channel probabilities",
                "threshold >=0.5 of channel 1",
            ],
            "not_covered": [
                "model inference",
                "patch extraction/stitching and session",
                "160-cube patch behavior",
                "intensity normalization",
                "full preprocessing/reconstruction entrypoints",
                "NIfTI file writer",
                "DICOM conversion",
            ],
            "dependency_versions": {
                "numpy": np.__version__,
                "nibabel": nib.__version__,
                "scipy": scipy.__version__,
                "skimage": skimage.__version__,
            },
            "cases": reports,
        }
    except Exception as error:
        status = 2
        output = {
            "source_commit": SOURCE_SHA,
            "exit_status": status,
            "error": str(error),
            "scope": "fail closed; source subset or probe could not execute",
        }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, indent=2) + "\n")
    print(
        json.dumps(
            {
                "output": str(args.output),
                "exit_status": status,
                "suite_expectations_met": output.get("suite_expectations_met"),
                "error": output.get("error"),
            }
        )
    )
    return status


if __name__ == "__main__":
    raise SystemExit(main())
