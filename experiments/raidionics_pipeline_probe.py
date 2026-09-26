"""Research-only synthetic Raidionics pipeline subset; no backend/runtime import.

Cached source definitions are hash pinned. A deterministic fake session exercises
patch stitching, never a model. --oracle-only verifies the independent checkers
without any ignored source cache. Selected known-bad cases exit 2.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import itertools
import json
from math import ceil
from pathlib import Path
from types import SimpleNamespace

import nibabel as nib
import numpy as np
from nibabel.processing import resample_to_output

try:
    from experiments import raidionics_geometry_probe as geometry
except ModuleNotFoundError:
    import raidionics_geometry_probe as geometry

SOURCE_SHA = geometry.SOURCE_SHA
SOURCE_FILES = dict(geometry.SOURCE_FILES, **{
    "raidionicsseg/Inference/predictions.py": "4a86d980dfacd7b86dce3775116e1fda5fdc1d3e17b147f2741348de463891a6",
})
ALLOWLIST = {
    "raidionicsseg/Utils/volume_utilities.py": (
        "padding_for_inference_both_ends_patchwise", "intensity_clipping",
        "__intensity_normalization_MRI", "intensity_normalization",
    ),
    "raidionicsseg/Utils/resample_or_resize.py": ("BaseResampler", "NibabelResampler"),
    "raidionicsseg/Inference/predictions.py": ("__run_predictions_patch",),
}
PATCH = (160, 160, 160)
PATCH_SHAPES = ((23, 28, 17), (159, 160, 161), (160, 160, 160), (177, 166, 169))
NEGATIVES = ("wrong_axis", "wrong_handedness", "lost_crop_offset", "source_identity", "stitch_hole", "shear")
LPS_RAS = np.diag((-1.0, -1.0, 1.0, 1.0))
BRIDGE_VERSION = "research-zyx-lps-xyz-ras-v1"


def config() -> SimpleNamespace:
    return SimpleNamespace(
        inference_batch_size=1, training_patch_size=list(PATCH), training_patch_offset=[0, 0, 0],
        predictions_overlapping_ratio=None, training_nb_classes=2,
        preprocessing_channels_order="channels_last", swap_training_input=False,
        training_activation_layer_included=True, new_axial_size=None,
        predictions_test_time_augmentation_iterations=0,
        normalization_method="default", imaging_modality="MRI",
        intensity_clipping_range=[0, 99.995], intensity_clipping_values=None,
    )


def activation_subset(node: ast.FunctionDef) -> ast.FunctionDef:
    """Remove only the pinned unreachable import branch; fail closed if requested."""
    node = geometry.deepcopy(node)
    matches = []
    for item in ast.walk(node):
        if isinstance(item, ast.If) and isinstance(item.test, ast.UnaryOp):
            operand = item.test.operand
            if (isinstance(item.test.op, ast.Not) and isinstance(operand, ast.Attribute)
                    and isinstance(operand.value, ast.Name) and operand.value.id == "parameters"
                    and operand.attr == "training_activation_layer_included"):
                matches.append(item)
    if len(matches) != 1:
        raise ValueError("activation branch differs from pinned subset")
    matches[0].body = ast.parse('raise ValueError("missing activation branch outside probe scope")').body
    return ast.fix_missing_locations(node)


def load_functions(root: Path) -> tuple[dict, list[dict]]:
    namespace, evidence = geometry.load_functions(root)
    namespace.update(ceil=ceil, tqdm=lambda sequence: sequence,
                     ConfigResources=SimpleNamespace,
                     ImagingModalityType=SimpleNamespace(MRI="MRI", CT="CT"),
                     resample_to_output=resample_to_output)
    manifest = json.loads((root / "source_manifest.json").read_text())
    hashes = {item["path"]: item["sha256"] for item in manifest["files"]}
    for relative, names in ALLOWLIST.items():
        path = root / relative
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != SOURCE_FILES[relative] or hashes.get(relative) != digest:
            raise ValueError("pinned source hash mismatch: " + relative)
        source = raw.decode()
        tree = ast.parse(source)
        for name in names:
            nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name == name]
            if len(nodes) != 1:
                raise ValueError("missing or duplicate allowlisted definition: " + name)
            original = nodes[0]
            node = activation_subset(original) if name == "__run_predictions_patch" else original
            geometry.validate_node(node)
            evidence.append({
                "path": relative, "definition": name, "file_sha256": digest,
                "original_definition_sha256": hashlib.sha256(ast.get_source_segment(source, original).encode()).hexdigest(),
                "executed_ast_sha256": hashlib.sha256(ast.dump(node, include_attributes=False).encode()).hexdigest(),
                "transformation": "optional missing-activation import branch replaced with fail-closed raise"
                if node is not original else None,
            })
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), namespace)
    return namespace, evidence


def validate_affine(affine: np.ndarray) -> np.ndarray:
    affine = np.asarray(affine, dtype=np.float64)
    if (affine.shape != (4, 4) or not np.isfinite(affine).all()
            or not np.allclose(affine[3], (0, 0, 0, 1), atol=1e-10, rtol=0)):
        raise ValueError("invalid homogeneous affine")
    linear = affine[:3, :3]
    lengths = np.linalg.norm(linear, axis=0)
    if np.any(lengths <= 0) or not np.allclose((linear / lengths).T @ (linear / lengths), np.eye(3), atol=1e-7, rtol=0):
        raise ValueError("sheared or singular affine is not lossless")
    return affine.copy()


def source_binding(array_zyx, affine_lps, source_id: str) -> str:
    if not isinstance(source_id, str) or not source_id:
        raise ValueError("source identity required")
    array = np.ascontiguousarray(array_zyx)
    digest = hashlib.sha256()
    digest.update(BRIDGE_VERSION.encode())
    digest.update(source_id.encode())
    digest.update(str(array.shape).encode())
    digest.update(array.dtype.str.encode())
    digest.update(array.tobytes())
    digest.update(np.asarray(affine_lps, dtype="<f8").tobytes())
    return digest.hexdigest()


def prepare_bridge(array_zyx, affine_lps, source_id: str) -> dict:
    array = np.asarray(array_zyx)
    if array.ndim != 3 or not array.size or not np.isfinite(array).all():
        raise ValueError("bridge requires finite nonempty 3D array")
    affine = validate_affine(affine_lps)
    xyz = np.array(array.transpose(2, 1, 0), copy=True, order="C")
    ras = LPS_RAS @ affine
    for immutable in (xyz, affine, ras):
        immutable.flags.writeable = False
    return {"version": BRIDGE_VERSION, "source_id": source_id,
            "binding": source_binding(array, affine, source_id),
            "source_shape_zyx": tuple(array.shape), "affine_lps": affine,
            "array_xyz": xyz, "affine_ras": ras}


def restore_bridge(mask_xyz, returned_affine_ras, bridge, source_array, source_affine, source_id, returned_binding):
    if (bridge["version"] != BRIDGE_VERSION or source_id != bridge["source_id"]
            or source_binding(source_array, source_affine, source_id) != bridge["binding"]
            or returned_binding != bridge["binding"]):
        raise ValueError("source_identity_mismatch")
    if (tuple(np.shape(source_array)) != bridge["source_shape_zyx"]
            or not np.array_equal(bridge["array_xyz"], np.asarray(source_array).transpose(2, 1, 0))
            or not np.array_equal(bridge["affine_ras"], LPS_RAS @ np.asarray(source_affine))):
        raise ValueError("bridge_request_mismatch")
    if not np.array_equal(np.asarray(source_affine), bridge["affine_lps"]):
        raise ValueError("source_affine_mismatch")
    mask = np.asarray(mask_xyz)
    if mask.shape != bridge["array_xyz"].shape:
        raise ValueError("source_shape_mismatch")
    if not np.isfinite(mask).all() or not np.isin(mask, (0, 1)).all():
        raise ValueError("binary mask required")
    if not np.allclose(returned_affine_ras, bridge["affine_ras"], atol=1e-7, rtol=0):
        raise ValueError("source_affine_ras_mismatch")
    return np.ascontiguousarray(mask.transpose(2, 1, 0), dtype=np.uint8), bridge["affine_lps"].copy()


def bridge_oracle(array_zyx, affine_lps, bridge) -> dict:
    """Index/world oracle uses scalar indices, not the bridge array transform."""
    errors = []
    expected_shape = tuple(reversed(array_zyx.shape))
    if bridge["array_xyz"].shape != expected_shape:
        errors.append("bridge_shape_mismatch")
    landmarks = []
    points = [(0, 0, 0), tuple(n - 1 for n in array_zyx.shape),
              tuple(min(n - 1, p) for n, p in zip(array_zyx.shape, (3, 7, 5), strict=True))]
    for z, y, x in points:
        if bridge["array_xyz"].shape == expected_shape and bridge["array_xyz"][x, y, z] != array_zyx[z, y, x]:
            errors.append("bridge_axis_or_value_mismatch")
        lps = np.asarray(affine_lps) @ np.array((x, y, z, 1))
        ras = bridge["affine_ras"] @ np.array((x, y, z, 1))
        expected_ras = np.array((-lps[0], -lps[1], lps[2], 1))
        error = float(np.max(np.abs(ras - expected_ras)))
        if error > 1e-7:
            errors.append("bridge_handedness_or_world_mismatch")
        landmarks.append({"source_zyx": [z, y, x], "world_lps_mm": lps[:3].tolist(),
                          "world_ras_mm": ras[:3].tolist(), "max_error_mm": error})
    # Whole-array values ensure a lucky landmark cannot conceal a wrong axis.
    if bridge["array_xyz"].shape == expected_shape:
        for z in range(array_zyx.shape[0]):
            if not np.array_equal(bridge["array_xyz"][:, :, z].T, array_zyx[z]):
                errors.append("bridge_full_array_mismatch")
                break
    expected_affine = np.array(affine_lps, copy=True)
    expected_affine[0:2] *= -1
    if not np.allclose(bridge["affine_ras"], expected_affine, atol=1e-7, rtol=0):
        errors.append("bridge_full_affine_mismatch")
    return {"accepted": not errors, "errors": errors, "landmarks": landmarks,
            "source_shape_zyx": list(array_zyx.shape), "nifti_shape_xyz": list(bridge["array_xyz"].shape),
            "source_affine_lps": np.asarray(affine_lps).tolist(), "nifti_affine_ras": bridge["affine_ras"].tolist()}


def patch_plan(shape, patch=PATCH):
    """Independent anchored-window plan, including odd symmetric edge padding."""
    pads = tuple(max(0, (p - n + 1) // 2) for n, p in zip(shape, patch, strict=True))
    padded = tuple(n + 2 * pad for n, pad in zip(shape, pads, strict=True))
    starts = [tuple(min(i * p, n - p) for i in range((n + p - 1) // p)) for n, p in zip(padded, patch, strict=True)]
    boxes = list(itertools.product(*starts))
    return pads, padded, boxes


def coordinate_data(shape):
    x, y, z = np.ogrid[tuple(slice(n) for n in shape)]
    return (0.1 + x * 0.0001 + y * 0.00001 + z * 0.000001).astype(np.float32)


class FakeSession:
    """Tiny session protocol only; no ORT dependency or model asset exists."""
    def __init__(self, data, boxes, patch=PATCH):
        self.data = data
        self.boxes = boxes
        self.patch = patch
        self.calls = []

    def run(self, outputs, feeds):
        if outputs is not None or set(feeds) != {"input"}:
            raise ValueError("source no longer requests all outputs with input feed")
        count = len(self.calls)
        if count >= len(self.boxes):
            raise ValueError("unexpected extra fake call")
        block = feeds["input"]
        start = self.boxes[count]
        slices = tuple(slice(s, s + p) for s, p in zip(start, self.patch, strict=True))
        expected = self.data[(slice(None),) + slices + (slice(None),)]
        if block.shape != (1,) + tuple(self.patch) + (1,) or not np.array_equal(block, expected):
            raise ValueError("patch padding/index/order mismatch")
        signal = block[..., 0] + np.float32((count + 1) * 0.02)
        main = np.stack((1.0 - signal, signal), axis=-1).astype(np.float32)
        self.calls.append({"index": count + 1, "start": list(start), "input_shape": list(block.shape),
                           "requested_outputs": outputs})
        # Distinct auxiliary branch must not be selected by the official [0].
        return [main, np.full_like(main, 0.99)]


def stitch_oracle(shape, actual, call_count, patch=PATCH):
    pads, padded_shape, boxes = patch_plan(shape, patch)
    coverage = np.zeros(padded_shape, dtype=np.uint16)
    earliest = np.full(padded_shape, len(boxes) + 1, dtype=np.int16)
    latest = np.zeros(padded_shape, dtype=np.int16)
    for index, start in enumerate(boxes, 1):
        slices = tuple(slice(s, s + p) for s, p in zip(start, patch, strict=True))
        coverage[slices] += 1
        earliest[slices] = np.minimum(earliest[slices], index)
        latest[slices] = np.maximum(latest[slices], index)
    crop = tuple(slice(pad, pad + n) for pad, n in zip(pads, shape, strict=True))
    coverage, earliest, latest = (a[crop] for a in (coverage, earliest, latest))
    scalar = coordinate_data(shape)
    expected = np.stack((1.0 - (scalar + earliest * np.float32(0.02)),
                         scalar + latest * np.float32(0.02)), axis=-1).astype(np.float32)
    errors = []
    if actual.shape != expected.shape:
        errors.append("stitch_shape_mismatch")
    else:
        if not np.isfinite(actual).all() or np.any(actual == -100):
            errors.append("stitch_sentinel_or_nonfinite_hole")
        if not np.allclose(actual, expected, atol=2e-7, rtol=0):
            errors.append("stitch_max_or_main_output_mismatch")
    if call_count != len(boxes):
        errors.append("stitch_patch_count_mismatch")
    if np.any(coverage == 0):
        errors.append("independent_coverage_hole")
    return {"accepted": not errors, "errors": errors, "shape": list(shape), "padded_shape": list(padded_shape),
            "symmetric_padding_per_axis": list(pads), "expected_calls": len(boxes), "actual_calls": call_count,
            "independent_starts": [list(b) for b in boxes], "minimum_coverage": int(coverage.min()),
            "maximum_coverage": int(coverage.max()), "overlap_voxels": int(np.sum(coverage > 1)),
            "sentinel_voxels": int(np.sum(actual == -100)),
            "maximum_channel_sum": float(np.max(actual.sum(axis=-1))) if actual.shape == expected.shape else None,
            "max_abs_error": float(np.max(np.abs(actual - expected))) if actual.shape == expected.shape else None}


def run_patch(functions, shape):
    data = coordinate_data(shape)[None, ..., None]
    pads, _, boxes = patch_plan(shape)
    expected_pad = np.pad(data, ((0, 0),) + tuple((p, p) for p in pads) + ((0, 0),), mode="edge")
    padded, extras = functions["padding_for_inference_both_ends_patchwise"](data, list(PATCH))
    if extras != [v for p in pads for v in (p, p)] or not np.array_equal(padded, expected_pad):
        raise ValueError("source_padding_oracle_mismatch")
    fake = FakeSession(expected_pad, boxes)
    output = functions["__run_predictions_patch"](data, fake, config())
    report = stitch_oracle(shape, output, len(fake.calls))
    report["fake_calls"] = fake.calls
    return report


def normalization_oracle(volume, clipped, normalized):
    original = volume.copy()
    expected_clip = np.maximum(original, 0)
    # Independent linear percentile calculation of fixed 99.995 order statistic.
    flat = np.sort(expected_clip.ravel())
    rank = (flat.size - 1) * 0.99995
    low, high = int(np.floor(rank)), int(np.ceil(rank))
    upper = flat[low] + (flat[high] - flat[low]) * (rank - low)
    expected_clip = np.minimum(expected_clip, upper)
    minimum, maximum = expected_clip.min(), expected_clip.max()
    expected_norm = expected_clip.astype(np.float32)
    if maximum != minimum:
        expected_norm = (expected_norm - np.float32(minimum)) / np.float32(maximum - minimum)
    errors = []
    if not np.allclose(clipped, expected_clip, atol=1e-5, rtol=1e-7):
        errors.append("MRI_negative_or_percentile_clipping_mismatch")
    if normalized.dtype != np.float32 or not np.allclose(normalized, expected_norm, atol=2e-7, rtol=0):
        errors.append("default_minmax_normalization_mismatch")
    return {"accepted": not errors, "errors": errors, "percentile": [0, 99.995],
            "independent_upper_limit": float(upper), "normalized_range": [float(normalized.min()), float(normalized.max())],
            "dtype": str(normalized.dtype)}


def run_normalization(functions):
    volumes = [np.array([-40, -1, 0, 2, 3, 8, 15, 80, 50000], dtype=np.float32).reshape(3, 3, 1),
               np.full((3, 4, 2), 7, dtype=np.float32), np.zeros((3, 4, 2), dtype=np.float32)]
    reports = []
    for volume in volumes:
        before = volume.copy()
        clipped = functions["intensity_clipping"](volume, config())
        normalized = functions["intensity_normalization"](clipped, config())
        report = normalization_oracle(volume, clipped, normalized)
        if not np.array_equal(volume, before):
            report["errors"].append("input_mutated")
            report["accepted"] = False
        reports.append(report)
    return reports


def run_chain(functions, orientation):
    intensity, markers = geometry.phantom()
    # Nonbinary intensity ramp preserves the independent marker support.
    ramp = coordinate_data(intensity.shape)
    intensity[intensity > 0] += ramp[intensity > 0]
    distinct_intensities = int(np.unique(intensity).size)
    affine_ras = geometry.affine_for(orientation)
    affine_lps = LPS_RAS @ affine_ras
    source = intensity.transpose(2, 1, 0).copy()
    source_id = "synthetic-phantom-" + orientation
    bridge = prepare_bridge(source, affine_lps, source_id)
    bridge_report = bridge_oracle(source, affine_lps, bridge)
    original = nib.Nifti1Image(bridge["array_xyz"], bridge["affine_ras"])
    before_crop = original.get_fdata().copy()
    source_digest_before = source_binding(source, affine_lps, source_id)
    foreground, bbox = functions["crop_background_minimum"](original)
    cache_mutated = not np.array_equal(original.get_fdata(), before_crop)
    if source_digest_before != source_binding(source, affine_lps, source_id):
        raise ValueError("immutable source content changed during crop")
    if list(bbox) != geometry.BBOX:
        raise ValueError("source crop differs from independent phantom bounds")
    resampled = functions["NibabelResampler"](target_voxel_size=(1, 1, 1), order=1).resample(foreground)
    data = resampled.get_fdata()
    clipped = functions["intensity_clipping"](data, config())
    normalized = functions["intensity_normalization"](clipped, config())
    normalization = normalization_oracle(data, clipped, normalized)
    fake_calls = []

    class PointwiseFake:
        def run(self, outputs, feeds):
            if outputs is not None or set(feeds) != {"input"}:
                raise ValueError("unexpected fake protocol")
            block = feeds["input"]
            if block.shape != (1,) + PATCH + (1,):
                raise ValueError("unexpected composed fake patch shape")
            fake_calls.append(list(block.shape))
            # Fixed before all cases: normalized0.5->0, normalized1->1.
            # Threshold0.5 selects normalized >=0.75, no reference mask used.
            foreground_score = np.clip((block[..., 0] - 0.5) / 0.5, 0, 1)
            main = np.stack((1 - foreground_score, foreground_score), axis=-1).astype(np.float32)
            return [main, np.full_like(main, 0.99)]

    prediction = functions["__run_predictions_patch"](normalized[None, ..., None], PointwiseFake(), config())
    if np.any(prediction == -100) or not np.isfinite(prediction).all():
        raise ValueError("composed patch sentinel or nonfinite hole")
    functions["resize_dispatch_events"].clear()
    final = functions["__resample_predictions"](prediction, 2, bbox, original, foreground, resampled,
                                                "thresholding", "resample_first", False, "cpu")
    mask = (final[..., 1] >= 0.5).astype(np.uint8)
    candidate = functions["ensure_orthonormal_direction"](nib.Nifti1Image(mask, original.affine))
    restored, restored_affine = restore_bridge(candidate.get_fdata(), candidate.affine, bridge,
                                             source, affine_lps, source_id, bridge["binding"])
    geometry_report = geometry.grid_oracle(markers, affine_ras, restored.transpose(2, 1, 0),
                                          LPS_RAS @ restored_affine, exact=orientation == "exact_crop")
    errors = bridge_report["errors"] + normalization["errors"] + geometry_report["errors"]
    return {"accepted": not errors, "errors": errors, "orientation": orientation, "source_binding": bridge["binding"],
            "bridge": bridge_report, "normalization": normalization, "geometry": geometry_report,
            "crop_bbox": list(bbox), "source_distinct_intensities": distinct_intensities,
            "source_nifti_get_fdata_cache_mutated_by_crop": cache_mutated,
            "original_source_array_digest_unchanged": True, "crop_affine_keeps_original_origin": bool(np.array_equal(foreground.affine, original.affine)),
            "resampled_shape": list(resampled.shape), "resampled_affine": resampled.affine.tolist(),
            "threshold": 0.5, "foreground_channel": 1,
            "fake_mapping": "clip((actual_normalized_input-0.5)/0.5,0,1); no marker reference fed to fake",
            "source_patch_fake_call_shapes": fake_calls, "inverse_resize_calls": list(functions["resize_dispatch_events"])}


def run_negative(case):
    """Known-bad oracle-only controls; no source execution or source PASS implied."""
    intensity, markers = geometry.phantom()
    affine = geometry.affine_for("exact_crop")
    source = intensity.transpose(2, 1, 0).copy()
    lps = LPS_RAS @ affine
    bridge = prepare_bridge(source, lps, "synthetic-negative")
    if case == "shear":
        bad = lps.copy()
        bad[0, 1] += 0.3
        try:
            prepare_bridge(source, bad, "synthetic-negative")
        except ValueError as error:
            return {"accepted": False, "errors": [str(error)]}
        return {"accepted": True, "errors": []}
    if case == "source_identity":
        try:
            restore_bridge((markers > 0).astype(np.uint8), affine, bridge, source, lps,
                           "different-synthetic-source", bridge["binding"])
        except ValueError as error:
            return {"accepted": False, "errors": [str(error)]}
        return {"accepted": True, "errors": []}
    if case in ("wrong_axis", "wrong_handedness"):
        if case == "wrong_axis":
            bridge["array_xyz"] = bridge["array_xyz"][:, ::-1].copy()
        else:
            bridge["affine_ras"] = lps.copy()
        return bridge_oracle(source, lps, bridge)
    if case == "lost_crop_offset":
        broken = np.zeros(markers.shape, dtype=np.uint8)
        broken[:24, :26, :23] = (markers[3:27, 4:30, 2:25] > 0)
        return geometry.grid_oracle(markers, affine, broken, affine, exact=True)
    if case == "stitch_hole":
        shape = (6, 8, 10)
        signal = coordinate_data(shape) + np.float32(0.02)
        actual = np.stack((1 - signal, signal), axis=-1)
        actual[0, 0, 0] = -100
        return stitch_oracle(shape, actual, 1, patch=(10, 10, 10))
    raise ValueError("unknown negative case")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--oracle-only", action="store_true")
    parser.add_argument("--case", choices=NEGATIVES)
    args = parser.parse_args(argv)
    try:
        if args.oracle_only:
            if args.source_root:
                raise ValueError("oracle-only does not accept source-root")
            cases = [{"case": c, **run_negative(c)} for c in ([args.case] if args.case else NEGATIVES)]
            status = (0 if cases[0]["accepted"] else 2) if args.case else (0 if all(not r["accepted"] and r["errors"] for r in cases) else 2)
            report = {"scope": "synthetic independent checker controls only; source not executed", "cases": cases}
        else:
            if args.case or not args.source_root:
                raise ValueError("cached-source suite needs --source-root; negatives use --oracle-only")
            functions, evidence = load_functions(args.source_root.resolve())
            patch_reports = [run_patch(functions, shape) for shape in PATCH_SHAPES]
            normalization = run_normalization(functions)
            chains = [run_chain(functions, c) for c in ("exact_crop", "anisotropic", "axis_flip", "axis_permutation", "oblique")]
            negatives = [{"case": c, **run_negative(c)} for c in NEGATIVES]
            passed = all(r["accepted"] for r in patch_reports + normalization + chains) and all(not r["accepted"] and r["errors"] for r in negatives)
            status = 0 if passed else 2
            report = {"scope": "research-only cached-source synthetic pipeline subset; no product or clinical PASS",
                      "source_commit": SOURCE_SHA, "source_functions": evidence, "fixed_config": vars(config()),
                      "patches": patch_reports, "normalization": normalization, "chains": chains, "negative_controls": negatives,
                      "model_session_count": 0, "model_forward_count": 0, "patient_reads": False,
                      "stitched_channel_semantics": "source per-channel maximum preserved; sums may exceed1; no renormalization",
                      "executed": ["hash-pinned AST padding/patch subset with FakeSession.run(None)[0]",
                                   "hash-pinned minimum crop, MRI negative/percentile clipping and default normalization",
                                   "hash-pinned NibabelResampler, __resample_predictions with thresholding/resample_first branch arguments, orthonormalization",
                                   "research zyx-LPS to xyz-RAS bridge and source-bound inverse"],
                      "omitted": ["run_predictions session/ensembling/TTA entrypoint", "optional missing-activation branch (fail-closed replacement)",
                                  "run_pre_processing/prepare_pre_processing entrypoints and filesystem category loader",
                                  "foreground_selection.py absent from cached manifest; minimum crop called directly",
                                  "Brain model, actual model outputs/quality, real full-volume resource budget",
                                  "__cut_predictions/reconstruct_post_predictions entrypoints and postprocessing",
                                  "NIfTI disk writer, DICOM conversion and product adapter/admission integration"],
                      "substitutes": ["FakeSession deterministic main and distinct aux outputs",
                                      "deterministic fixed pointwise mapping of actual normalized input for composed-chain fake",
                                      "manual fixed channel1>=0.5 threshold after source inverse",
                                      "CPU-only inverse resize dispatcher inherited from geometry probe"],
                      "dependency_versions": {"numpy": np.__version__, "nibabel": nib.__version__,
                                              "scipy": geometry.scipy.__version__, "skimage": geometry.skimage.__version__}}
        report["exit_status"] = status
    except Exception as error:
        status = 2
        report = {"exit_status": status, "error": str(error), "scope": "fail closed; no source/model PASS"}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({"output": str(args.output), "exit_status": status, "error": report.get("error")}))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
