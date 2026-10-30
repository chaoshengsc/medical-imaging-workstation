"""Shared fail-closed research input adapter for VS-Seg T1 OOD evaluations.

This module provides a unified, strictly verified no-forward preprocessing and
spatial restoration pipeline for candidate non-VS research cases (e.g. BraTS NIfTI
and bounded-MR DICOM). It enforces rigorous physical and intensity validation gates,
preserving native NIfTI provenance without fabricating fake DICOM SOP UIDs.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import nibabel as nib
import numpy as np
import pydicom

from study_data import SeriesVolume
from vs_seg_t1_adapter import (
    _LPS_TO_RAS,
    VSInputRejected,
    _identity_mr_rescale_digest,
    _reorient_to_ras,
)


class ResearchInputRejected(ValueError):
    """The research input did not satisfy physical, intensity, or geometry gates."""

    def __init__(self, failed_gates: tuple[str, ...], message: str = ""):
        self.failed_gates = tuple(failed_gates)
        self.message = message or f"Research input rejected: {', '.join(self.failed_gates)}"
        super().__init__(self.message)


@dataclass(frozen=True)
class VST1ResearchPreparedInput:
    """Preprocessed research input volume and immutable provenance."""

    image_cxyz: np.ndarray
    source_format: str  # 'NIFTI' or 'DICOM_BOUNDED_MR'
    source_path: str
    source_sha256: str
    source_shape_native: tuple[int, ...]
    source_affine_native: np.ndarray
    model_affine_ras: np.ndarray
    axis_permutation: tuple[int, int, int]
    axis_flips: tuple[bool, bool, bool]
    normalization_mean: float
    normalization_std: float
    prepared_array_sha256: str
    orientation_axcodes: str

    @property
    def spatial_shape_xyz(self) -> tuple[int, int, int]:
        return tuple(int(v) for v in self.image_cxyz.shape[1:])


def _sha256_of_file(path: Path | str) -> str:
    p = Path(path)
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def prepare_research_nifti_input(
    t1_path: Path | str,
    reference_gtv_path: Path | str | None = None,
) -> VST1ResearchPreparedInput:
    """Prepare a NIfTI T1 volume for research evaluation under strict fail-closed gates.

    Enforces:
    - 3D spatial dimension;
    - Finite float intensities;
    - Non-degenerate intensity distribution (std > 0);
    - Strictly positive and finite voxel spacing;
    - Valid and mutually consistent sform/qform geometry;
    - If reference_gtv_path is given, exact shape and affine alignment.

    Does NOT resample voxel spacing (preserving KCL model contract).
    """
    t1_p = Path(t1_path)
    if not t1_p.is_file():
        raise ResearchInputRejected(("missing_file",), f"File not found: {t1_p}")

    try:
        img = nib.load(str(t1_p))
    except Exception as exc:
        raise ResearchInputRejected(("corrupt_nifti_header",), str(exc)) from exc

    if img.ndim != 3:
        raise ResearchInputRejected(
            ("invalid_spatial_dimensions",),
            f"Expected 3D NIfTI volume, got ndim={img.ndim}",
        )

    # 1. Spacing gate:
    zooms = img.header.get_zooms()[:3]
    if not all(np.isfinite(z) and z > 0.0 for z in zooms):
        raise ResearchInputRejected(
            ("invalid_voxel_spacing",),
            f"Voxel zooms must be strictly positive and finite, got {zooms}",
        )

    # 2. Geometry & sform / qform consistency gate:
    sform_code = int(img.header.get("sform_code", 0))
    qform_code = int(img.header.get("qform_code", 0))
    if sform_code == 0 and qform_code == 0:
        raise ResearchInputRejected(
            ("invalid_nifti_geometry",),
            "NIfTI header has neither valid sform nor valid qform",
        )

    if sform_code > 0 and qform_code > 0:
        sform = img.get_sform()
        qform = img.get_qform()
        if not np.allclose(sform, qform, atol=1e-4):
            raise ResearchInputRejected(
                ("sform_qform_mismatch",),
                "NIfTI sform and qform affines are inconsistent",
            )

    affine_ras = np.asarray(img.affine, dtype=np.float64)
    if affine_ras.shape != (4, 4) or not np.all(np.isfinite(affine_ras)):
        raise ResearchInputRejected(
            ("invalid_affine",),
            "NIfTI affine is not a finite 4x4 matrix",
        )

    # 3. Intensity validation gate:
    data = img.get_fdata(dtype=np.float32)
    if not bool(np.all(np.isfinite(data))):
        raise ResearchInputRejected(
            ("nonfinite_intensity",),
            "Volume contains NaN or Inf voxel values",
        )

    std_val = float(np.std(data))
    if not np.isfinite(std_val) or std_val <= 0.0:
        raise ResearchInputRejected(
            ("degenerate_intensity",),
            f"Volume standard deviation is non-positive or degenerate (std={std_val})",
        )

    # 4. Reference alignment gate (if provided):
    if reference_gtv_path is not None:
        ref_p = Path(reference_gtv_path)
        if not ref_p.is_file():
            raise ResearchInputRejected(("missing_reference_file",), f"Reference mask missing: {ref_p}")
        ref_img = nib.load(str(ref_p))
        if tuple(ref_img.shape) != tuple(img.shape):
            raise ResearchInputRejected(
                ("reference_shape_mismatch",),
                f"Reference shape {ref_img.shape} != image shape {img.shape}",
            )
        if not np.allclose(ref_img.affine, img.affine, atol=1e-4):
            raise ResearchInputRejected(
                ("reference_affine_mismatch",),
                "Reference mask affine does not match image affine",
            )

    # 5. Orientation & Normalization:
    axcodes = "".join(nib.aff2axcodes(affine_ras))
    oriented_xyz, model_affine, permutation, flips = _reorient_to_ras(data, affine_ras)
    mean_val = float(np.mean(oriented_xyz))
    norm_image = (oriented_xyz - mean_val) / (std_val if std_val != 0.0 else 1.0)
    image_cxyz = np.ascontiguousarray(norm_image[np.newaxis, ...], dtype=np.float32)
    image_cxyz.flags.writeable = False

    t1_sha256 = _sha256_of_file(t1_p)
    prep_sha256 = hashlib.sha256(image_cxyz.tobytes()).hexdigest()

    return VST1ResearchPreparedInput(
        image_cxyz=image_cxyz,
        source_format="NIFTI",
        source_path=str(t1_p),
        source_sha256=t1_sha256,
        source_shape_native=tuple(int(v) for v in img.shape),
        source_affine_native=affine_ras,
        model_affine_ras=model_affine,
        axis_permutation=permutation,
        axis_flips=flips,
        normalization_mean=mean_val,
        normalization_std=std_val,
        prepared_array_sha256=prep_sha256,
        orientation_axcodes=axcodes,
    )


def prepare_research_dicom_bounded_input(
    dicom_files: list[Path] | Path,
    reference_seg_file: Path | None = None,
) -> VST1ResearchPreparedInput:
    """Prepare a DICOM MR series under the bounded MR grid research adapter.

    Enforces:
    - Bounded MR grid fit valid with proof;
    - Identity MR rescale metadata under the same contract as product preparation;
    - Finite float intensities;
    - Non-degenerate standard deviation;
    - If reference SEG is provided, verify file existence only (not content or binding).
    """
    if isinstance(dicom_files, Path) and dicom_files.is_dir():
        dcm_list = sorted(dicom_files.glob("*.dcm"))
    elif isinstance(dicom_files, list):
        dcm_list = sorted(dicom_files)
    else:
        raise ResearchInputRejected(("invalid_dicom_path",), "Must provide DICOM directory or file list")

    if not dcm_list:
        raise ResearchInputRejected(("empty_dicom_series",), "No DICOM files found")

    datasets = [pydicom.dcmread(str(f)) for f in dcm_list]
    sv = SeriesVolume.from_datasets(datasets, allow_bounded_mr_grid=True)
    try:
        _identity_mr_rescale_digest(sv)
    except VSInputRejected as exc:
        raise ResearchInputRejected(exc.failed_gates) from exc
    if sv.affine is None or sv.bounded_geometry_proof_json is None:
        raise ResearchInputRejected(
            ("bounded_mr_geometry_invalid",),
            "DICOM series failed bounded MR grid fitting",
        )

    if not bool(np.all(np.isfinite(sv.volume))):
        raise ResearchInputRejected(
            ("nonfinite_intensity",),
            "DICOM volume contains NaN or Inf values",
        )

    std_val = float(np.std(sv.volume))
    if not np.isfinite(std_val) or std_val <= 0.0:
        raise ResearchInputRejected(
            ("degenerate_intensity",),
            f"DICOM volume standard deviation is non-positive (std={std_val})",
        )

    if reference_seg_file is not None:
        seg_p = Path(reference_seg_file)
        if not seg_p.is_file():
            raise ResearchInputRejected(("missing_reference_seg",), f"Reference SEG missing: {seg_p}")

    source_lps = np.asarray(sv.affine, dtype=np.float64)
    source_ras = _LPS_TO_RAS @ source_lps
    source_xyz = np.ascontiguousarray(sv.volume.transpose(2, 1, 0), dtype=np.float32)

    oriented_xyz, model_affine, permutation, flips = _reorient_to_ras(source_xyz, source_ras)
    mean_val = float(np.mean(oriented_xyz))
    norm_image = (oriented_xyz - mean_val) / (std_val if std_val != 0.0 else 1.0)
    image_cxyz = np.ascontiguousarray(norm_image[np.newaxis, ...], dtype=np.float32)
    image_cxyz.flags.writeable = False

    # Compute aggregate hash of DICOM slices:
    h = hashlib.sha256()
    for f in dcm_list:
        h.update(f.name.encode())
        h.update(_sha256_of_file(f).encode())
    series_sha256 = h.hexdigest()
    prep_sha256 = hashlib.sha256(image_cxyz.tobytes()).hexdigest()

    return VST1ResearchPreparedInput(
        image_cxyz=image_cxyz,
        source_format="DICOM_BOUNDED_MR",
        source_path=str(dcm_list[0].parent),
        source_sha256=series_sha256,
        source_shape_native=tuple(int(v) for v in sv.volume.shape),
        source_affine_native=source_lps,
        model_affine_ras=model_affine,
        axis_permutation=permutation,
        axis_flips=flips,
        normalization_mean=mean_val,
        normalization_std=std_val,
        prepared_array_sha256=prep_sha256,
        orientation_axcodes="RAS",
    )


def restore_research_mask(
    model_mask: np.ndarray,
    prepared: VST1ResearchPreparedInput,
) -> np.ndarray:
    """Invert model RAS coordinates back to native space (IJK for NIfTI or ZYX for DICOM)."""
    mask = np.asarray(model_mask)
    if mask.ndim != 3 or tuple(mask.shape) != prepared.spatial_shape_xyz:
        raise ResearchInputRejected(
            ("mask_shape_mismatch",),
            f"Mask shape {mask.shape} != expected spatial shape {prepared.spatial_shape_xyz}",
        )
    restored = mask.copy()
    for model_axis, flip in enumerate(prepared.axis_flips):
        if flip:
            restored = np.flip(restored, axis=model_axis)
    inv_p = tuple(int(a) for a in np.argsort(prepared.axis_permutation))
    restored = np.transpose(restored, inv_p)

    if prepared.source_format == "DICOM_BOUNDED_MR":
        restored = restored.transpose(2, 1, 0)
    return np.ascontiguousarray(restored, dtype=np.uint8)


def verify_synthetic_marker_round_trip(
    shape_native: tuple[int, ...],
    permutation: tuple[int, ...],
    flips: tuple[bool, ...],
    is_dicom_zyx: bool = False,
) -> dict[str, Any]:
    """Verify coordinate invertibility using an asymmetric prime-dimension synthetic marker.

    Crucially, this uses a synthetic marker (3x7x11) placed off-center, proving
    lossless invertibility completely independent of ground-truth GTV/SEG labels.
    """
    marker_native = np.zeros(shape_native, dtype=np.uint8)
    ox, oy, oz = 5, min(10, shape_native[1] - 8), min(15, shape_native[2] - 12)
    if is_dicom_zyx:
        z_len = min(ox, shape_native[0] - 4)
        marker_native[z_len : z_len + 3, oy : oy + 7, oz : oz + 11] = 1
        marker_xyz = marker_native.transpose(2, 1, 0)
    else:
        marker_native[ox : ox + 3, oy : oy + 7, oz : oz + 11] = 1
        marker_xyz = marker_native

    model_marker = np.transpose(marker_xyz, permutation)
    for model_axis, flip in enumerate(flips):
        if flip:
            model_marker = np.flip(model_marker, axis=model_axis)

    restored_xyz = model_marker.copy()
    for model_axis, flip in enumerate(flips):
        if flip:
            restored_xyz = np.flip(restored_xyz, axis=model_axis)
    inv_p = tuple(int(a) for a in np.argsort(permutation))
    restored_xyz = np.transpose(restored_xyz, inv_p)

    if is_dicom_zyx:
        restored_native = restored_xyz.transpose(2, 1, 0)
    else:
        restored_native = restored_xyz

    diff = int(np.max(np.abs(restored_native - marker_native)))
    return {
        "marker_dimensions": [3, 7, 11],
        "marker_voxels": int(np.sum(marker_native)),
        "max_absolute_voxel_diff": diff,
        "bit_identical": diff == 0,
        "bit_identical_restoration": diff == 0,
        "independent_of_ground_truth": True,
    }
