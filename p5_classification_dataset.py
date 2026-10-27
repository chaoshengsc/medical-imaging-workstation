"""Reusable PyTorch / NumPy Dataset loader, patient split audit, and distribution inspection.

Contracts:
1. Safe loading: Loads (2, 64, 64, 64) float32 ROIs strictly with allow_pickle=False.
2. Patient-level split validation: Guarantees zero patient leakage between train and val,
   and strictly quarantines sealed test benchmarks.
3. Distribution audit: Inspects class counts, source dataset provenance, and native voxel spacing.
4. Scientific disclaimers explicitly preserved:
   - 64^3 array shape is an index-space cube, NOT physically isotropic.
   - Cross-dataset source bias across differing acquisition protocols is unresolved.
   - Reference-mask-guided cropped patch is NOT an automated full-volume detector.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np

# Sealed VS benchmark cases that must never appear in training or validation splits
SEALED_TEST_CASES = {
    f"VS-SEG-{i:03d}" for i in range(203, 251) if i not in {208, 219, 227}
}

CLASS_NAME_TO_LABEL = {
    "schwannoma": 0,
    "vestibular_schwannoma": 0,
    "meningioma": 1,
    "glioma": 2,
}

LABEL_TO_CLASS_NAME = {
    0: "schwannoma",
    1: "meningioma",
    2: "glioma",
}


class DatasetContractViolation(ValueError):
    """Raised when data loader or patient split contracts are breached."""


class LesionROIDataset:
    """Reusable dataset for standardized 3D tumor ROIs.

    Each item yields:
    - roi_tensor: np.ndarray of shape (2, 64, 64, 64), float32.
      * Channel 0: brain-masked normalized ceT1 intensity [-5.0, 5.0].
      * Channel 1: binary lesion mask [0.0, 1.0].
    - label: int (0: schwannoma, 1: meningioma, 2: glioma).
    - metadata: dict containing patient ID, source dataset, and native spatial mapping.
    """

    def __init__(self, roi_paths: list[Path | str], split_name: str = "unspecified"):
        self.split_name = split_name
        self.records: list[dict[str, Any]] = []
        self._load_and_validate_all(roi_paths)

    def _load_and_validate_all(self, roi_paths: list[Path | str]) -> None:
        for p in roi_paths:
            npz_p = Path(p)
            if not npz_p.is_file():
                raise FileNotFoundError(f"ROI file not found: {npz_p}")

            # Strict allow_pickle=False load
            with np.load(npz_p, allow_pickle=False) as data:
                if "roi_array" not in data:
                    raise DatasetContractViolation(f"Missing 'roi_array' in {npz_p}")
                arr = data["roi_array"]

                if arr.shape != (2, 64, 64, 64):
                    raise DatasetContractViolation(f"Invalid shape {arr.shape} in {npz_p}; expected (2, 64, 64, 64)")
                if arr.dtype != np.float32:
                    raise DatasetContractViolation(f"Invalid dtype {arr.dtype} in {npz_p}; expected float32")
                if not np.all(np.isfinite(arr)):
                    raise DatasetContractViolation(f"Non-finite values found in {npz_p}")

                # Intensity check
                c0 = arr[0]
                if np.min(c0) < -5.001 or np.max(c0) > 5.001:
                    raise DatasetContractViolation(f"Normalized intensity out of range in {npz_p}: [{np.min(c0)}, {np.max(c0)}]")

                # Decode metadata strictly without pickle
                meta = None
                if "metadata_bytes" in data:
                    raw_bytes = bytes(data["metadata_bytes"])
                    meta = json.loads(raw_bytes.decode("utf-8"))

            if meta is None:
                # Companion JSON fallback
                companion = npz_p.with_suffix(".json")
                if companion.is_file():
                    meta = json.loads(companion.read_text(encoding="utf-8"))
                else:
                    raise DatasetContractViolation(f"Could not load metadata safely without pickle for {npz_p}")

            patient_id = meta.get("patient_id") or meta.get("case_id")
            if not patient_id:
                raise DatasetContractViolation(f"Missing patient_id in metadata of {npz_p}")

            tumor_type = str(meta.get("tumor_type") or meta.get("disease_class", "")).lower()
            if tumor_type not in CLASS_NAME_TO_LABEL:
                raise DatasetContractViolation(f"Unknown tumor type '{tumor_type}' in {npz_p}")

            label = CLASS_NAME_TO_LABEL[tumor_type]

            self.records.append({
                "npz_path": npz_p,
                "patient_id": patient_id,
                "tumor_type": tumor_type,
                "label": label,
                "metadata": meta,
            })

    def __len__(self) -> int:
        return len(self.records)

    def __getitem__(self, idx: int) -> tuple[np.ndarray, int, dict[str, Any]]:
        rec = self.records[idx]
        with np.load(rec["npz_path"], allow_pickle=False) as data:
            arr = np.copy(data["roi_array"])
        return arr, rec["label"], rec["metadata"]

    @property
    def patient_ids(self) -> set[str]:
        return {r["patient_id"] for r in self.records}


def verify_patient_level_split(
    train_paths: list[Path | str],
    val_paths: list[Path | str],
) -> dict[str, Any]:
    """Verify strict patient-level separation between train and validation cohorts.

    Enforces:
    1. Zero patient ID overlap between train and validation.
    2. Zero leakage from quarantined sealed benchmark cases.
    """
    train_ds = LesionROIDataset(train_paths, split_name="train")
    val_ds = LesionROIDataset(val_paths, split_name="val")

    train_patients = train_ds.patient_ids
    val_patients = val_ds.patient_ids

    # 1. Leakage check between train and val
    overlap = train_patients.intersection(val_patients)
    if overlap:
        raise DatasetContractViolation(
            f"FATAL: Patient leakage detected between train and val sets: {sorted(overlap)}"
        )

    # 2. Leakage check with sealed benchmark
    sealed_in_train = train_patients.intersection(SEALED_TEST_CASES)
    if sealed_in_train:
        raise DatasetContractViolation(
            f"FATAL: Sealed test cases found in training set: {sorted(sealed_in_train)}"
        )

    sealed_in_val = val_patients.intersection(SEALED_TEST_CASES)
    if sealed_in_val:
        raise DatasetContractViolation(
            f"FATAL: Sealed test cases found in validation set: {sorted(sealed_in_val)}"
        )

    return {
        "status": "PASS",
        "verdict": "PATIENT_SPLIT_ISOLATION_VERIFIED",
        "train_patients_count": len(train_patients),
        "val_patients_count": len(val_patients),
        "train_samples_count": len(train_ds),
        "val_samples_count": len(val_ds),
        "overlap_count": 0,
        "sealed_test_overlap_count": 0,
    }


def inspect_dataset_distributions(
    train_ds: LesionROIDataset,
    val_ds: LesionROIDataset,
) -> dict[str, Any]:
    """Inspect class, dataset source, and native physical resolution distributions.

    Explicitly includes disclaimers regarding:
    - 64^3 index dimensions vs physical spacing.
    - Unresolved cross-dataset domain shifts.
    - Reference mask cropping vs automated detection.
    """
    def summarize_split(ds: LesionROIDataset) -> dict[str, Any]:
        class_counts = {name: 0 for name in LABEL_TO_CLASS_NAME.values()}
        source_counts: dict[str, int] = {}
        spacings = []

        for r in ds.records:
            c_name = LABEL_TO_CLASS_NAME[r["label"]]
            class_counts[c_name] += 1
            src = r["metadata"].get("source_dataset", "unknown")
            source_counts[src] = source_counts.get(src, 0) + 1

            sm = r["metadata"].get("spatial_mapping", {})
            sp = sm.get("original_voxel_spacing")
            if sp:
                spacings.append(sp)

        return {
            "total_samples": len(ds),
            "unique_patients": len(ds.patient_ids),
            "class_counts": class_counts,
            "source_dataset_counts": source_counts,
            "voxel_spacing_samples": spacings[:5],
        }

    train_summary = summarize_split(train_ds)
    val_summary = summarize_split(val_ds)

    return {
        "schema": "mui-p5-distribution-audit-v1",
        "train_split": train_summary,
        "val_split": val_summary,
        "scientific_disclaimers": {
            "grid_is_index_cubic_not_physically_isotropic": (
                "The array dimensions (64, 64, 64) represent a uniform 3D index grid, "
                "NOT physically isotropic voxels. In native scans, voxel spacing is anisotropic "
                "(e.g. in-plane 0.4-1.0 mm vs slice thickness 1.0-1.5 mm). The physical bounding "
                "box extent is (64*dx, 64*dy, 64*dz) mm."
            ),
            "cross_dataset_source_bias_unresolved": (
                "Different tumor classes originate from distinct datasets (TCIA VS-SEG, "
                "BraTS-MEN-RT, and ReMIND). Acquisition variations (field strengths, skull-stripping "
                "status, coil profiles, reconstruction filters, and institutional annotation conventions) "
                "are NOT eliminated by patch normalization and remain an active domain gap."
            ),
            "reference_mask_guided_patch_not_full_volume_detector": (
                "The ROIs are extracted by centering a bounding box around known ground-truth lesion masks. "
                "This isolates classification feasibility under known localization, and does NOT prove "
                "automated full-volume detection, localization, or false-positive rejection."
            ),
        },
    }
