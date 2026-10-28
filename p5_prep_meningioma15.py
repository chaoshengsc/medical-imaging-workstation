"""BraTS Meningioma 15-case targeted batch extraction, spatial mapping, and visual QC.

Contracts:
- Cases: 15 qualified BraTS-MEN-RT cases (10 train / 5 val candidate split).
- Extraction: Standardized (2, 64, 64, 64) float32 ROI centered on lesion center of mass.
- Serialization: Pure allow_pickle=False reloadable .npz with uint8 metadata_bytes and companion .json.
- Spatial mapping: Complete native geometry, bounding box physical extents, and explicit disclaimers:
  * 64^3 array shape is an index-space grid, NOT physically isotropic.
  * Cross-dataset acquisition bias between BraTS NIfTI and TCIA DICOM is unresolved.
- Visual inspection: 3-panel Axial/Coronal/Sagittal PNG overlays.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import zipfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

import nibabel as nib
import numpy as np

from p5_data_pipeline import (
    QUARANTINED_EVALUATION_BRATS,
    TARGET_ROI_SHAPE,
    extract_standardized_3d_roi,
    generate_3panel_visual_overlay,
    save_roi_artifact_and_metadata,
    verify_safe_roi_reload,
)

BATCH15_MENINGIOMA_CASES = [
    # 9 cases from earlier exploration
    "BraTS-MEN-RT-0498-1",
    "BraTS-MEN-RT-0299-1",
    "BraTS-MEN-RT-0478-1",
    "BraTS-MEN-RT-0422-1",
    "BraTS-MEN-RT-0528-1",
    "BraTS-MEN-RT-0200-1",
    "BraTS-MEN-RT-0298-1",
    "BraTS-MEN-RT-0260-1",
    "BraTS-MEN-RT-0406-1",
    # 6 new verified cases from zip
    "BraTS-MEN-RT-0002-1",
    "BraTS-MEN-RT-0003-1",
    "BraTS-MEN-RT-0004-1",
    "BraTS-MEN-RT-0005-1",
    "BraTS-MEN-RT-0006-1",
    "BraTS-MEN-RT-0007-1",
]

# Earliest 15 non-quarantined cases with both t1c and gtv in the local archive.
# 0008, 0010, 0012, 0013, 0014 lack a complete pair in this archive.
TRAINING_MENINGIOMA_CASES = [
    f"BraTS-MEN-RT-{number:04d}-1"
    for number in (2, 3, 4, 5, 6, 7, 9, 11, 15, 16, 17, 18, 20, 22, 23)
]


def validate_training_cases(cases: list[str], archive_names: set[str]) -> None:
    """Fail before extraction if any candidate is quarantined or lacks paired inputs."""
    if len(cases) != 15 or len(set(cases)) != 15:
        raise ValueError("Training cohort must contain 15 distinct cases")
    forbidden = set(cases).intersection(QUARANTINED_EVALUATION_BRATS)
    if forbidden:
        raise ValueError(f"Quarantined evaluation cases in training cohort: {sorted(forbidden)}")
    for case_id in cases:
        prefix = f"BraTS-MEN-RT-Train-v2/{case_id}/{case_id}"
        if any(f"{prefix}_{suffix}.nii.gz" not in archive_names for suffix in ("t1c", "gtv")):
            raise ValueError(f"Missing paired t1c/gtv for training case: {case_id}")


def extract_meningioma_training_batch15(project_root: Path) -> dict[str, Any]:
    """Create a separate training cohort without overwriting development artifacts."""
    output_dir = project_root / "Annotation_Projects" / "meningioma-training-batch15"
    if output_dir.exists():
        raise FileExistsError(f"Training batch already exists: {output_dir}")
    brats_zip = (
        project_root / "Annotation_Projects" / "research_model_artifacts"
        / "brats-men-rt-20260928" / "BraTS2024-MEN-RT-TrainingData.zip"
    )
    with zipfile.ZipFile(brats_zip) as zf:
        validate_training_cases(TRAINING_MENINGIOMA_CASES, set(zf.namelist()))
    return extract_meningioma_batch15(project_root, output_dir, TRAINING_MENINGIOMA_CASES)


def _file_sha256(path: Path | str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def load_nifti_from_zip(
    zf: zipfile.ZipFile, zip_path_str: str
) -> nib.Nifti1Image:
    raw_gz = zf.read(zip_path_str)
    with gzip.GzipFile(fileobj=io.BytesIO(raw_gz)) as gz:
        decompressed_bytes = gz.read()
    return nib.Nifti1Image.from_bytes(decompressed_bytes)


def extract_meningioma_batch15(
    project_root: Path,
    output_dir: Path,
    cases: list[str] = BATCH15_MENINGIOMA_CASES,
) -> dict[str, Any]:
    """Extract standardized 3D ROIs for 15 Meningioma cases from local BraTS assets."""
    ann_root = project_root / "Annotation_Projects"
    research_root = ann_root / "research_model_artifacts"
    brats_zip = research_root / "brats-men-rt-20260928" / "BraTS2024-MEN-RT-TrainingData.zip"
    if not brats_zip.is_file():
        raise FileNotFoundError(f"BraTS archive missing: {brats_zip}")

    roi_dir = output_dir / "rois"
    roi_dir.mkdir(parents=True, exist_ok=True)
    png_dir = roi_dir / "png"
    png_dir.mkdir(parents=True, exist_ok=True)

    extracted_cases = []
    manifest_records = []

    with zipfile.ZipFile(brats_zip, "r") as zf:
        for case_id in cases:
            t1c_name = f"BraTS-MEN-RT-Train-v2/{case_id}/{case_id}_t1c.nii.gz"
            gtv_name = f"BraTS-MEN-RT-Train-v2/{case_id}/{case_id}_gtv.nii.gz"

            nii_img = load_nifti_from_zip(zf, t1c_name)
            nii_gtv = load_nifti_from_zip(zf, gtv_name)

            # Transpose NIfTI (x, y, z) into canonical radiological (z, y, x) order
            img_zyx = np.ascontiguousarray(
                np.transpose(np.asanyarray(nii_img.dataobj), (2, 1, 0)),
                dtype=np.float32,
            )
            mask_zyx = np.ascontiguousarray(
                np.transpose(np.asanyarray(nii_gtv.dataobj), (2, 1, 0)),
                dtype=np.uint8,
            )

            voxel_spacing = [float(x) for x in nii_img.header.get_zooms()[:3]]
            affine_4x4 = nii_img.affine.tolist()

            # Extract standardized (2, 64, 64, 64) ROI
            roi_tensor, spatial_mapping = extract_standardized_3d_roi(
                img_zyx, mask_zyx, nii_img.affine, target_shape=TARGET_ROI_SHAPE
            )

            # Construct comprehensive metadata
            metadata = {
                "patient_id": case_id,
                "case_id": case_id,
                "tumor_type": "meningioma",
                "disease_class": "meningioma",
                "source_dataset": "BraTS2024_MEN_RT",
                "source_zip": brats_zip.name,
                "source_image_member": t1c_name,
                "source_mask_member": gtv_name,
                "target_roi_name": "GTV",
                "annotation_semantic": "Gross Tumor Volume (Radiation Therapy Planning GTV)",
                "foreground_voxels": int(np.count_nonzero(mask_zyx)),
                "roi_tensor_shape": list(roi_tensor.shape),
                "roi_tensor_dtype": str(roi_tensor.dtype),
                "spatial_mapping": asdict(spatial_mapping),
                "grid_is_index_cubic_not_physically_isotropic": True,
                "grid_spacing_note": (
                    "ROI array shape (64, 64, 64) represents uniform index grid dimensions, "
                    "NOT physically isotropic voxel spacing. Physical voxel spacing is inherited "
                    f"from native NIfTI acquisition spacing {voxel_spacing} mm; "
                    "physical bounding box extent is (64*dx, 64*dy, 64*dz) mm."
                ),
                "cross_dataset_source_bias_note": (
                    "BraTS-MEN-RT data originates from pre-processed, co-registered NIfTI scans "
                    "from radiation therapy cohorts. Cross-dataset source bias against TCIA native "
                    "DICOM acquisitions (differing skull stripping, coil sensitivity profiles, "
                    "scanner vendors, resolution) is an open research domain gap and NOT resolved "
                    "by array cropping."
                ),
                "uncertainties": {
                    "gtv_contour_semantic_uncertainty": (
                        "根据 BraTS-MEN-RT 官方挑战赛说明（LaBella et al.），标注采用放疗计划 GTV。"
                        "放疗靶区可能涉及手术床或邻近硬膜增厚等考量，未经病理或放疗方案逐例确认前不认定为已证实确定事实。"
                    ),
                    "postoperative_status_uncertainty": (
                        "缺失既往手术史及初发 vs 术后复发状态分层字段，作为已知数据限制保留记录。"
                    ),
                },
            }

            # Save ROI artifact
            npz_path = roi_dir / f"{case_id}_roi.npz"
            save_roi_artifact_and_metadata(roi_tensor, metadata, npz_path)

            # Verify safe reload strictly under allow_pickle=False
            reload_check = verify_safe_roi_reload(npz_path)

            # Generate visual QC 3-panel overlay
            png_path = png_dir / f"{case_id}_overlay.png"
            generate_3panel_visual_overlay(roi_tensor, png_path)

            extracted_cases.append({
                "patient_id": case_id,
                "foreground_voxels": int(np.count_nonzero(mask_zyx)),
                "native_shape_zyx": list(img_zyx.shape),
                "native_spacing_xyz": voxel_spacing,
                "roi_npz_path": npz_path.name,
                "roi_png_path": png_path.name,
                "reload_verified": reload_check["status"] in ("PASS", "PASS_SAFE_RELOAD_VERIFIED"),
                "spatial_center_world_ras": spatial_mapping.roi_world_center_xyz,
                "bounding_box_extent_mm": spatial_mapping.roi_physical_extent_xyz,
            })

            manifest_records.append({
                "patient_id": case_id,
                "t1c_zip_path": t1c_name,
                "gtv_zip_path": gtv_name,
                "native_shape_zyx": list(img_zyx.shape),
                "native_spacing_xyz": voxel_spacing,
                "affine": affine_4x4,
                "foreground_voxels": int(np.count_nonzero(mask_zyx)),
                "license": "Creative Commons Attribution-NonCommercial 4.0 International (CC BY-NC 4.0)",
            })

    # Summary
    summary = {
        "status": "COMPLETED",
        "dataset_name": "BraTS2024-MEN-RT",
        "total_extracted_rois": len(extracted_cases),
        "cases": extracted_cases,
        "grid_is_index_cubic_not_physically_isotropic": True,
        "cross_dataset_source_bias_unresolved": True,
    }
    summary_file = output_dir / "roi_extraction_summary.json"
    summary_file.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    manifest = {
        "manifest_version": "1.0",
        "dataset": "BraTS2024-MEN-RT",
        "total_cases": len(manifest_records),
        "cases": manifest_records,
    }
    manifest_file = output_dir / "manifest.json"
    manifest_file.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--training-batch", action="store_true")
    args = parser.parse_args()
    root = Path.cwd()
    if args.training_batch:
        res = extract_meningioma_training_batch15(root)
    else:
        dest = root / "Annotation_Projects" / "meningioma-batch15"
        print(f"Extracting 15 Meningioma ROIs to {dest}...")
        res = extract_meningioma_batch15(root, dest)
    print(f"Done. Extracted: {res['total_extracted_rois']} cases.")
