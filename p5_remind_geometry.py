"""Research-only ReMIND SEG-to-MR geometry validation and ROI export."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from dataclasses import asdict
from pathlib import Path

import numpy as np
import pydicom
from scipy.ndimage import affine_transform

from p5_data_pipeline import (
    extract_standardized_3d_roi,
    generate_3panel_visual_overlay,
    save_roi_artifact_and_metadata,
    verify_safe_roi_reload,
)
from p5_remind_batch import file_sha256, sha256, validate_cached_manifest, validate_zip, write_json

MR_FIT_MM = 0.01
SEG_RESIDUAL_MM = 0.001


def _vec(values, n: int) -> np.ndarray:
    v = np.asarray(values, dtype=np.float64)
    if v.shape != (n,) or not np.isfinite(v).all():
        raise ValueError("missing or nonfinite geometry vector")
    return v


def _orientation(values) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    ori = _vec(values, 6)
    x, y = ori[:3], ori[3:]
    if abs(np.linalg.norm(x) - 1) > 1e-4 or abs(np.linalg.norm(y) - 1) > 1e-4 or abs(np.dot(x, y)) > 1e-4:
        raise ValueError("invalid IOP axes")
    normal = np.cross(x, y)
    if abs(np.linalg.norm(normal) - 1) > 1e-4:
        raise ValueError("invalid IOP normal")
    return x, y, normal


def _spacing(values) -> np.ndarray:
    v = _vec(values, 2)
    if np.any(v <= 0):
        raise ValueError("nonpositive spacing")
    return v


def mr_volume(slices: list, patient: str, series_uid: str, study_uid: str):
    """Fit a regular sorted IPP grid; record maximum cumulative fit residual."""
    if len(slices) < 2:
        raise ValueError("MR requires at least two slices")
    first = slices[0]
    x, y, normal = _orientation(first.ImageOrientationPatient)
    spacing = _spacing(first.PixelSpacing)
    rows, cols = int(first.Rows), int(first.Columns)
    frame_uid = str(first.FrameOfReferenceUID)
    sops = set()
    positions = []
    for ds in slices:
        if str(ds.PatientID) != patient or str(ds.StudyInstanceUID) != study_uid or str(ds.SeriesInstanceUID) != series_uid or str(ds.FrameOfReferenceUID) != frame_uid:
            raise ValueError("MR Patient/Study/Series/FoR mismatch")
        if int(ds.Rows) != rows or int(ds.Columns) != cols:
            raise ValueError("MR matrix mismatch")
        if np.max(np.abs(_vec(ds.ImageOrientationPatient, 6) - _vec(first.ImageOrientationPatient, 6))) > 1e-5 or np.max(np.abs(_spacing(ds.PixelSpacing) - spacing)) > 1e-4:
            raise ValueError("MR orientation or spacing mismatch")
        sop = str(ds.SOPInstanceUID)
        if sop in sops:
            raise ValueError("duplicate MR SOP Instance UID")
        sops.add(sop)
        positions.append(_vec(ds.ImagePositionPatient, 3))
    positions = np.asarray(positions)
    order = np.argsort(positions @ normal)
    sorted_pos = positions[order]
    distances = np.diff(sorted_pos @ normal)
    if np.any(distances <= 0):
        raise ValueError("duplicate or reversed MR slice positions")
    indices = np.arange(len(slices), dtype=np.float64)
    slice_vector = np.polyfit(indices, sorted_pos, 1)[0]
    step = float(np.dot(slice_vector, normal))
    if step <= 0 or not np.isfinite(step):
        raise ValueError("invalid MR slice step")
    origin = np.mean(sorted_pos, axis=0) - np.mean(indices) * slice_vector
    fitted = origin + indices[:, None] * slice_vector
    residual = float(np.max(np.linalg.norm(sorted_pos - fitted, axis=1)))
    if residual > MR_FIT_MM:
        raise ValueError(f"MR cumulative IPP fit residual {residual:.6f} mm exceeds research bound")
    affine_lps = np.eye(4)
    affine_lps[:3, 0] = x * spacing[1]
    affine_lps[:3, 1] = y * spacing[0]
    affine_lps[:3, 2] = slice_vector
    affine_lps[:3, 3] = origin
    affine_ras = np.diag([-1.0, -1.0, 1.0, 1.0]) @ affine_lps
    stack = []
    for i in order:
        ds = slices[int(i)]
        pixels = np.asarray(ds.pixel_array, dtype=np.float32)
        if pixels.shape != (rows, cols):
            raise ValueError("unexpected MR pixel matrix")
        pixels = pixels * float(getattr(ds, "RescaleSlope", 1)) + float(getattr(ds, "RescaleIntercept", 0))
        if not np.isfinite(pixels).all():
            raise ValueError("nonfinite MR pixels")
        stack.append(pixels)
    return np.stack(stack), affine_lps, affine_ras, frame_uid, sops, {"mr_cumulative_fit_residual_mm": residual, "mr_slice_step_mm": step}


def _functional_item(ds, frame, name: str):
    seq = getattr(frame, name, None)
    if seq is None:
        seq = getattr(ds.SharedFunctionalGroupsSequence[0], name, None)
    if seq is None or len(seq) != 1:
        raise ValueError(f"SEG {name} missing/ambiguous")
    return seq[0]


def _explicit_refs(seg) -> tuple[set[str], set[str]]:
    series, sops = set(), set()
    def walk(node):
        for elem in node:
            if elem.keyword == "ReferencedSeriesSequence":
                for item in elem.value:
                    series.add(str(getattr(item, "SeriesInstanceUID", "")))
            if elem.keyword == "SourceImageSequence":
                for item in elem.value:
                    sops.add(str(getattr(item, "ReferencedSOPInstanceUID", "")))
            if elem.VR == "SQ":
                for item in elem.value:
                    walk(item)
    walk(seg)
    return series - {""}, sops - {""}


def seg_mask(seg, shape, affine_lps, patient, study_uid, frame_uid, mr_series_uid, mr_sops, seg_series_uid=None):
    if str(seg.PatientID) != patient or str(seg.StudyInstanceUID) != study_uid or str(seg.FrameOfReferenceUID) != frame_uid:
        raise ValueError("SEG Patient/Study/FoR mismatch")
    if seg_series_uid is not None and str(seg.SeriesInstanceUID) != seg_series_uid:
        raise ValueError("SEG SeriesInstanceUID differs from manifest")
    if str(seg.Modality) != "SEG" or str(seg.SegmentationType).upper() != "BINARY" or len(seg.SegmentSequence) != 1:
        raise ValueError("SEG must be binary and have exactly one segment")
    segment_number = int(seg.SegmentSequence[0].SegmentNumber)
    series_refs, sop_refs = _explicit_refs(seg)
    if series_refs and series_refs != {mr_series_uid}:
        raise ValueError("SEG explicitly references another MR series")
    if sop_refs and not sop_refs.issubset(mr_sops):
        raise ValueError("SEG SourceImage references other MR SOPs")
    frames = np.asarray(seg.pixel_array)
    if frames.ndim == 2:
        frames = frames[None]
    if frames.ndim != 3 or frames.shape[0] != int(seg.NumberOfFrames) or len(seg.PerFrameFunctionalGroupsSequence) != frames.shape[0]:
        raise ValueError("SEG frame count/matrix mismatch")
    mask = np.zeros(shape, dtype=np.uint8)
    inverse = np.linalg.inv(affine_lps)
    worst = 0.0
    occupied = np.zeros(shape, dtype=np.uint8)
    for i, frame in enumerate(seg.PerFrameFunctionalGroupsSequence):
        sid = int(_functional_item(seg, frame, "SegmentIdentificationSequence").ReferencedSegmentNumber)
        if sid != segment_number:
            raise ValueError("SEG frame selects another segment")
        ori = _vec(_functional_item(seg, frame, "PlaneOrientationSequence").ImageOrientationPatient, 6)
        measures = _functional_item(seg, frame, "PixelMeasuresSequence")
        spacing = _spacing(measures.PixelSpacing)
        seg_x = ori[:3] * spacing[1]
        seg_y = ori[3:] * spacing[0]
        position = _vec(_functional_item(seg, frame, "PlanePositionSequence").ImagePositionPatient, 3)
        ijk = (inverse @ np.r_[position, 1.0])[:3]
        rounded = np.rint(ijk).astype(int)
        world_residual = float(np.linalg.norm(affine_lps[:3, :3] @ (ijk - rounded)))
        worst = max(worst, world_residual)
        if world_residual > SEG_RESIDUAL_MM:
            raise ValueError(f"SEG frame {i} off MR grid by {world_residual:.6f} mm")
        x0, y0, z = map(int, rounded)
        h, w = frames[i].shape
        if z < 0 or z >= shape[0] or x0 < 0 or y0 < 0 or x0 + w > shape[2] or y0 + h > shape[1]:
            raise ValueError("SEG frame outside MR grid")
        for cx in (0, w - 1):
            for cy in (0, h - 1):
                actual = position + cx * seg_x + cy * seg_y
                expected = affine_lps[:3, 3] + affine_lps[:3, :3] @ np.array([x0 + cx, y0 + cy, z])
                corner_residual = float(np.linalg.norm(actual - expected))
                worst = max(worst, corner_residual)
                if corner_residual > SEG_RESIDUAL_MM:
                    raise ValueError(f"SEG frame {i} corner off MR grid by {corner_residual:.6f} mm")
        if np.any(occupied[z, y0:y0+h, x0:x0+w]):
            raise ValueError("duplicate or overlapping SEG frame mapping")
        occupied[z, y0:y0+h, x0:x0+w] = 1
        pixels = frames[i]
        if not np.all((pixels == 0) | (pixels == 1)):
            raise ValueError("SEG pixels are nonbinary")
        mask[z, y0:y0+h, x0:x0+w] |= pixels.astype(np.uint8)
    if not np.any(mask):
        raise ValueError("empty SEG mask")
    return mask, {"seg_max_grid_residual_mm": worst, "dicom_reference_status": "explicit" if series_refs or sop_refs else "descriptive_plus_geometry_research_binding", "segment_number": segment_number, "segment_label": str(seg.SegmentSequence[0].SegmentLabel)}


def seg_native_volume(seg, patient, study_uid, frame_uid, mr_series_uid, mr_sops, seg_series_uid):
    """Validate SEG's own regular voxel grid; no MR integer-grid assumption."""
    if str(seg.PatientID) != patient or str(seg.StudyInstanceUID) != study_uid or str(seg.FrameOfReferenceUID) != frame_uid:
        raise ValueError("SEG Patient/Study/FoR mismatch")
    if str(seg.SeriesInstanceUID) != seg_series_uid:
        raise ValueError("SEG SeriesInstanceUID differs from manifest")
    if str(seg.Modality) != "SEG" or str(seg.SegmentationType).upper() != "BINARY" or len(seg.SegmentSequence) != 1:
        raise ValueError("SEG must be binary and have exactly one segment")
    segment_number = int(seg.SegmentSequence[0].SegmentNumber)
    series_refs, sop_refs = _explicit_refs(seg)
    if series_refs and series_refs != {mr_series_uid}:
        raise ValueError("SEG explicitly references another MR series")
    if sop_refs and not sop_refs.issubset(mr_sops):
        raise ValueError("SEG SourceImage references other MR SOPs")
    frames = np.asarray(seg.pixel_array)
    if frames.ndim == 2:
        frames = frames[None]
    if frames.ndim != 3 or frames.shape[0] != int(seg.NumberOfFrames) or len(seg.PerFrameFunctionalGroupsSequence) != frames.shape[0]:
        raise ValueError("SEG frame count/matrix mismatch")
    if frames.shape[1:] != (int(seg.Rows), int(seg.Columns)) or not np.all((frames == 0) | (frames == 1)):
        raise ValueError("SEG matrix or binary pixels invalid")
    positions = []
    orientation0 = None
    spacing0 = None
    declared_step = None
    for frame in seg.PerFrameFunctionalGroupsSequence:
        sid = int(_functional_item(seg, frame, "SegmentIdentificationSequence").ReferencedSegmentNumber)
        if sid != segment_number:
            raise ValueError("SEG frame selects another segment")
        orientation = _vec(_functional_item(seg, frame, "PlaneOrientationSequence").ImageOrientationPatient, 6)
        x, y, normal = _orientation(orientation)
        measures = _functional_item(seg, frame, "PixelMeasuresSequence")
        spacing = _spacing(measures.PixelSpacing)
        between = float(getattr(measures, "SpacingBetweenSlices", 0))
        if not np.isfinite(between) or between < 0:
            raise ValueError("invalid SEG declared slice spacing")
        if orientation0 is None:
            orientation0, spacing0, declared_step = orientation, spacing, between
        elif np.max(np.abs(orientation - orientation0)) > 1e-5 or np.max(np.abs(spacing - spacing0)) > 1e-4 or abs(between - declared_step) > SEG_RESIDUAL_MM:
            raise ValueError("irregular SEG direction or spacing")
        positions.append(_vec(_functional_item(seg, frame, "PlanePositionSequence").ImagePositionPatient, 3))
    positions = np.asarray(positions)
    if len(positions) < 2:
        raise ValueError("SEG requires at least two frames for slice-grid fit")
    order = np.argsort(positions @ normal)
    sorted_pos = positions[order]
    distances = np.diff(sorted_pos @ normal)
    if np.any(distances <= 0):
        raise ValueError("duplicate SEG frame position")
    indices = np.arange(len(positions), dtype=np.float64)
    step_vector = np.polyfit(indices, sorted_pos, 1)[0]
    step = float(np.dot(step_vector, normal))
    if step <= 0 or not np.isfinite(step) or (declared_step and abs(step - declared_step) > SEG_RESIDUAL_MM):
        raise ValueError("SEG fitted slice spacing differs from declared spacing")
    origin = np.mean(sorted_pos, axis=0) - np.mean(indices) * step_vector
    residual = float(np.max(np.linalg.norm(sorted_pos - (origin + indices[:, None] * step_vector), axis=1)))
    if residual > SEG_RESIDUAL_MM:
        raise ValueError(f"irregular SEG frame grid residual {residual:.6f} mm")
    affine = np.eye(4, dtype=np.float64)
    affine[:3, 0] = x * spacing0[1]
    affine[:3, 1] = y * spacing0[0]
    affine[:3, 2] = step_vector
    affine[:3, 3] = origin
    if abs(np.linalg.det(affine[:3, :3])) < 1e-8:
        raise ValueError("singular SEG affine")
    source = frames[order].astype(np.uint8)
    if not np.any(source):
        raise ValueError("empty SEG mask")
    evidence = {
        "seg_grid_fit_residual_mm": residual,
        "seg_slice_step_mm": step,
        "seg_sorted_frame_indices": [int(i) for i in order],
        "seg_affine_lps_xyz": affine.tolist(),
        "seg_source_mask_sha256": hashlib.sha256(source.tobytes()).hexdigest(),
        "dicom_reference_status": "explicit" if series_refs or sop_refs else "descriptive_plus_geometry_research_binding",
        "segment_number": segment_number,
        "segment_label": str(seg.SegmentSequence[0].SegmentLabel),
    }
    return source, affine, evidence


_P = np.array([[0, 0, 1, 0], [0, 1, 0, 0], [1, 0, 0, 0], [0, 0, 0, 1]], dtype=np.float64)


def pullback_nearest_seg(source_zyx, seg_affine_xyz, mr_shape_zyx, mr_affine_xyz):
    """Pull SEG physical centers onto MR voxels by nearest-neighbor interpolation."""
    source = np.asarray(source_zyx)
    if source.ndim != 3 or not np.all((source == 0) | (source == 1)) or not np.any(source):
        raise ValueError("source SEG mask must be nonempty binary 3D")
    seg_affine = np.asarray(seg_affine_xyz, dtype=np.float64)
    mr_affine = np.asarray(mr_affine_xyz, dtype=np.float64)
    if seg_affine.shape != (4, 4) or mr_affine.shape != (4, 4) or not np.isfinite(seg_affine).all() or not np.isfinite(mr_affine).all():
        raise ValueError("invalid physical affine")
    if abs(np.linalg.det(seg_affine[:3, :3])) < 1e-8 or abs(np.linalg.det(mr_affine[:3, :3])) < 1e-8:
        raise ValueError("singular physical affine")
    foreground = np.argwhere(source > 0)
    mr_from_seg = _P @ np.linalg.inv(mr_affine) @ seg_affine @ _P
    mapped = (mr_from_seg[:3, :3] @ foreground.T + mr_from_seg[:3, 3:4]).T
    shape = np.asarray(mr_shape_zyx, dtype=np.int64)
    if shape.shape != (3,) or np.any(shape <= 0):
        raise ValueError("invalid MR output shape")
    if np.any(mapped < -0.5) or np.any(mapped >= shape - 0.5):
        raise ValueError("SEG foreground physical centers outside MR voxel support")
    source_from_mr = _P @ np.linalg.inv(seg_affine) @ mr_affine @ _P
    result = affine_transform(source.astype(np.uint8), source_from_mr[:3, :3],
                              offset=source_from_mr[:3, 3], output_shape=tuple(map(int, shape)),
                              order=0, mode="grid-constant", cval=0, prefilter=False)
    original_count = int(np.count_nonzero(source))
    new_count = int(np.count_nonzero(result))
    if not new_count:
        raise ValueError("nearest-neighbor pullback produced empty MR mask")
    original_volume = original_count * abs(float(np.linalg.det(seg_affine[:3, :3])))
    new_volume = new_count * abs(float(np.linalg.det(mr_affine[:3, :3])))
    return result, {
        "resample_method": "physical_nearest_neighbor_pullback_research",
        "transform_mr_zyx_to_seg_zyx": source_from_mr.tolist(),
        "original_foreground_voxels": original_count,
        "resampled_foreground_voxels": new_count,
        "original_physical_volume_mm3": original_volume,
        "resampled_physical_volume_mm3": new_volume,
        "physical_volume_ratio_resampled_over_original": new_volume / original_volume,
        "source_foreground_all_inside_mr_voxel_support": True,
    }


def _read_zip_dicoms(archive_bytes: bytes, count: int, bound: int):
    validate_zip(io.BytesIO(archive_bytes), count, bound)
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as z:
        return [pydicom.dcmread(io.BytesIO(z.read(n))) for n in z.namelist() if n.lower().endswith(".dcm")]


def _verified_zip_snapshot(path: Path, record: dict):
    if not record or record.get("status") != "complete":
        raise ValueError("ZIP is not complete in download ledger")
    data = path.read_bytes()
    digest = sha256(data)
    if digest != record.get("sha256"):
        raise ValueError("ZIP snapshot differs from completed download ledger")
    return data, digest


def export_case(case: dict, root: Path, *, resample_research: bool = False) -> dict:
    patient = case["patient_id"]
    mr_item, seg_item = case["series"]
    ledger = json.loads((root / "transfer_ledger.json").read_text())["series"]
    def load(item):
        path = root / "series-zips" / patient / (item["modality"] + ".zip")
        blob, digest = _verified_zip_snapshot(path, ledger.get(item["series_instance_uid"]))
        return _read_zip_dicoms(blob, item["image_count"], item["official_uncompressed_bytes"]), digest
    mr, mr_hash = load(mr_item)
    segs, seg_hash = load(seg_item)
    if len(segs) != 1:
        raise ValueError("expected one SEG DICOM instance")
    image, affine_lps, affine_ras, frame_uid, mr_sops, mr_evidence = mr_volume(mr, patient, mr_item["series_instance_uid"], mr_item["study_instance_uid"])
    if resample_research:
        source, seg_affine, seg_evidence = seg_native_volume(
            segs[0], patient, mr_item["study_instance_uid"], frame_uid,
            mr_item["series_instance_uid"], mr_sops, seg_item["series_instance_uid"]
        )
        mask, resample_evidence = pullback_nearest_seg(source, seg_affine, image.shape, affine_lps)
        seg_evidence.update(resample_evidence)
    else:
        mask, seg_evidence = seg_mask(segs[0], image.shape, affine_lps, patient, mr_item["study_instance_uid"], frame_uid, mr_item["series_instance_uid"], mr_sops, seg_item["series_instance_uid"])
        seg_evidence["resample_method"] = "none_strict_direct_grid"
    tensor, mapping = extract_standardized_3d_roi(image, mask, affine_ras)
    if tensor.shape != (2, 64, 64, 64) or tensor.dtype != np.float32:
        raise ValueError("unexpected ROI output shape/dtype")
    metadata = {"patient_id": patient, "source_dataset": "ReMIND", "tumor_type": "glioma", "histopathology": case["histopathology"], "who_grade": case["who_grade"], "clinical_sha256": json.loads((root / "manifest.json").read_text())["clinical_sha256"], "mr_series_uid": mr_item["series_instance_uid"], "seg_series_uid": seg_item["series_instance_uid"], "mr_zip_sha256": mr_hash, "seg_zip_sha256": seg_hash, "foreground_voxels": int(np.count_nonzero(mask)), "spatial_mapping": asdict(mapping), "geometry_evidence": {**mr_evidence, **seg_evidence}, "classification_scope": "reference_mask_assisted_prototype_not_automatic"}
    out = root / "rois" / f"{patient}_roi.npz"
    save_roi_artifact_and_metadata(tensor, metadata, out)
    reload_receipt = verify_safe_roi_reload(out)
    png = root / "rois" / "png" / f"{patient}_overlay.png"
    generate_3panel_visual_overlay(tensor, png)
    receipt = {"patient_id": patient, "status": "exported", "roi_npz": str(out.relative_to(root)), "overlay_png": str(png.relative_to(root)), "roi_sha256": file_sha256(out), "overlay_sha256": file_sha256(png), "reload": reload_receipt, "geometry_evidence": metadata["geometry_evidence"]}
    write_json(root / "receipts" / f"{patient}.json", receipt)
    return receipt


def export_batch(manifest: dict, root: Path, *, resample_research: bool = False) -> dict:
    validate_cached_manifest(manifest, root)
    results = []
    strict_by_patient = {}
    if resample_research:
        strict = json.loads((root / "strict-grid-summary.json").read_text())
        strict_by_patient = {r["patient_id"]: r for r in strict["cases"]}
        if set(strict_by_patient) != {c["patient_id"] for c in manifest["cases"]} or strict.get("exported") != 10 or strict.get("failed") != 5:
            raise ValueError("strict-grid snapshot is incomplete or unexpected")
    for case in manifest["cases"]:
        patient = case["patient_id"]
        if resample_research and strict_by_patient[patient]["status"] == "exported":
            snapshot = (root / "strict-grid-receipts" / f"{patient}.json").read_bytes()
            current = (root / "receipts" / f"{patient}.json").read_bytes()
            if current != snapshot:
                raise ValueError(f"{patient}: strict receipt changed")
            receipt = json.loads(snapshot)
            if file_sha256(root / receipt["roi_npz"]) != receipt["roi_sha256"] or file_sha256(root / receipt["overlay_png"]) != receipt["overlay_sha256"]:
                raise ValueError(f"{patient}: strict ROI or PNG changed")
            results.append(receipt)
            continue
        if resample_research and not strict_by_patient[patient].get("error", "").startswith("ValueError: SEG frame "):
            raise ValueError(f"{patient}: strict failure is not an off-grid SEG frame")
        try:
            results.append(export_case(case, root, resample_research=resample_research))
        except Exception as exc:
            result = {"patient_id": patient, "status": "failed", "error": f"{type(exc).__name__}: {exc}"}
            write_json(root / "receipts" / f"{patient}.json", result)
            results.append(result)
        write_json(root / "roi_extraction_summary.json", {"schema": "mui-remind-glioma-roi-summary-v1", "export_mode": "physical_nearest_neighbor_research" if resample_research else "strict_direct_grid", "exported": sum(r["status"] == "exported" for r in results), "failed": sum(r["status"] == "failed" for r in results), "cases": results})
    if resample_research:
        write_json(root / "roi_extraction_summary.json", {"schema": "mui-remind-glioma-roi-summary-v1", "export_mode": "physical_nearest_neighbor_research", "exported": sum(r["status"] == "exported" for r in results), "failed": sum(r["status"] == "failed" for r in results), "cases": results})
    failures = [r for r in results if r["status"] == "failed"]
    if failures:
        raise RuntimeError(f"ROI export partial: {len(failures)} of {len(results)} cases failed; see roi_extraction_summary.json")
    return {"cases": results}
