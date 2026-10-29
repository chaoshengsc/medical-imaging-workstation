"""Reusable PyTorch / NumPy Dataset loader, patient split audit, and distribution inspection.

Contracts:
1. Safe loading: Loads (2, 64, 64, 64) float32 ROIs strictly with allow_pickle=False.
2. Patient-level split validation: Checks documented local patient aliases between train
   and val, and quarantines known benchmark cases. Cross-source duplicates without a
   recorded identity link remain unresolved.
3. Distribution audit: Inspects class counts, source dataset provenance, and native voxel spacing.
4. Scientific disclaimers explicitly preserved:
   - 64^3 array shape is an index-space cube, NOT physically isotropic.
   - Cross-dataset source bias across differing acquisition protocols is unresolved.
   - Reference-mask-guided cropped patch is NOT an automated full-volume detector.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any

import numpy as np

# Sealed VS benchmark cases that must never appear in training or validation splits
SEALED_TEST_CASES = {
    f"VS-SEG-{i:03d}" for i in range(203, 251) if i not in {208, 219, 227}
}
# Mirrors QUARANTINED_EVALUATION_BRATS in p5_data_pipeline.py.
QUARANTINED_BRATS_EVAL_CASES = {
    "BraTS-MEN-RT-0298-1", "BraTS-MEN-RT-0260-1", "BraTS-MEN-RT-0406-1",
    "BraTS-MEN-RT-0498-1", "BraTS-MEN-RT-0299-1", "BraTS-MEN-RT-0478-1",
    "BraTS-MEN-RT-0422-1", "BraTS-MEN-RT-0528-1", "BraTS-MEN-RT-0200-1",
}
NONTRAIN_VS_CASES = SEALED_TEST_CASES | {"VS-SEG-002", "VS-SEG-003", "VS-SEG-202"}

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


VS_SOURCES = {"tcia_vestibular_schwannoma_seg", "vs-seg", "tcia-vs-seg"}
VS_CASE_RE = re.compile(r"(?:vs-seg-|case_)(\d{3})(?:_[a-z][a-z0-9_]*)?", re.IGNORECASE)
BRATS_CASE_RE = re.compile(r"brats-men-rt-\d{4}-\d+", re.IGNORECASE)


def _patient_key(patient_id: str, source: Any) -> str:
    """Canonicalize documented VS aliases within the VS source only."""
    raw = patient_id.strip()
    namespace, separator, local_id = raw.rpartition("::")
    if not separator and "/" in raw:
        namespace, separator, local_id = raw.partition("/")
    source_name = source.strip().lower() if isinstance(source, str) else ""
    namespace_name = namespace.strip().lower() if separator else ""
    identifier = local_id.strip() if separator else raw
    match = VS_CASE_RE.fullmatch(identifier)
    if match:
        if (source_name and source_name not in VS_SOURCES) or (
            namespace_name and namespace_name not in VS_SOURCES | {"tcia"}
        ):
            raise DatasetContractViolation(f"VS identity conflicts with source or namespace: {raw}")
        return f"VS-SEG-{match.group(1)}"
    if BRATS_CASE_RE.fullmatch(identifier):
        if (source_name and source_name != "brats2024_men_rt") or (
            namespace_name and namespace_name != "brats2024_men_rt"
        ):
            raise DatasetContractViolation(f"BraTS identity conflicts with source or namespace: {raw}")
        return "BraTS-MEN-RT-" + identifier[len("BraTS-MEN-RT-"):]
    return f"{namespace_name or source_name}::{identifier.casefold()}"


def _read_roi(path: Path, *, allow_control: bool = False) -> tuple[np.ndarray, dict[str, Any], str, str]:
    """Read an ROI without pickle; controls are admitted only with explicit candidate metadata."""
    npz_bytes = path.read_bytes()
    digest = hashlib.sha256(npz_bytes)
    npz_sha256 = digest.hexdigest()
    with np.load(io.BytesIO(npz_bytes), allow_pickle=False) as data:
        if "roi_array" not in data:
            raise DatasetContractViolation(f"Missing 'roi_array' in {path}")
        arr = data["roi_array"]
        if arr.shape != (2, 64, 64, 64):
            raise DatasetContractViolation(f"Invalid shape {arr.shape} in {path}; expected (2, 64, 64, 64)")
        if arr.dtype != np.float32:
            raise DatasetContractViolation(f"Invalid dtype {arr.dtype} in {path}; expected float32")
        if not np.all(np.isfinite(arr)):
            raise DatasetContractViolation(f"Non-finite values found in {path}")
        c0 = arr[0]
        if np.min(c0) < -5.001 or np.max(c0) > 5.001:
            raise DatasetContractViolation(f"Normalized intensity out of range in {path}: [{np.min(c0)}, {np.max(c0)}]")
        mask = arr[1]
        if not np.all((mask == 0) | (mask == 1)):
            raise DatasetContractViolation(f"ROI mask must be binary in {path}")
        if "metadata_bytes" in data:
            encoded = data["metadata_bytes"]
            if encoded.dtype != np.uint8 or encoded.ndim != 1:
                raise DatasetContractViolation(f"Metadata bytes must be a uint8 vector in {path}")
            try:
                meta = json.loads(encoded.tobytes().decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise DatasetContractViolation(f"Invalid safe JSON metadata in {path}") from exc
        else:
            companion = path.with_suffix(".json")
            if not companion.is_file():
                raise DatasetContractViolation(f"Could not load metadata safely without pickle for {path}")
            companion_bytes = companion.read_bytes()
            digest.update(companion_bytes)
            try:
                meta = json.loads(companion_bytes.decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise DatasetContractViolation(f"Invalid safe JSON metadata in {path}") from exc

    if not isinstance(meta, dict):
        raise DatasetContractViolation(f"Metadata must be a JSON object in {path}")
    ids = [meta[field] for field in ("patient_id", "case_id") if field in meta]
    if not ids or any(not isinstance(value, str) or not value.strip() for value in ids):
        raise DatasetContractViolation(f"Missing or invalid patient identity in {path}")
    source = meta.get("source_dataset")
    if len(ids) == 2 and _patient_key(ids[0], source) != _patient_key(ids[1], source):
        raise DatasetContractViolation(f"Conflicting patient_id and case_id in {path}")
    filename_id = path.stem.removesuffix("_roi")
    known_filename = VS_CASE_RE.fullmatch(filename_id) or BRATS_CASE_RE.fullmatch(filename_id)
    if known_filename and _patient_key(filename_id, source) != _patient_key(ids[0], source):
        raise DatasetContractViolation(f"Filename and metadata patient identity conflict in {path}")

    types = [meta[field] for field in ("tumor_type", "disease_class") if field in meta]
    if any(not isinstance(value, str) or value.strip().lower() not in CLASS_NAME_TO_LABEL for value in types):
        raise DatasetContractViolation(f"Missing or unknown tumor type in {path}")
    if len(types) == 2 and CLASS_NAME_TO_LABEL[types[0].strip().lower()] != CLASS_NAME_TO_LABEL[types[1].strip().lower()]:
        raise DatasetContractViolation(f"Conflicting tumor_type and disease_class in {path}")
    control_marked = (meta.get("roi_kind") == "WITHIN_PATIENT_LOCAL_ANATOMICAL_CONTROL"
                      or meta.get("status") == "CANDIDATE_PENDING_REVIEW"
                      or "ground_truth_negative" in meta)
    if control_marked:
        if not allow_control:
            raise DatasetContractViolation(f"Negative or unconfirmed control is not a labeled lesion in {path}")
        if (meta.get("roi_kind") != "WITHIN_PATIENT_LOCAL_ANATOMICAL_CONTROL"
                or meta.get("status") != "CANDIDATE_PENDING_REVIEW"
                or meta.get("ground_truth_negative") is not False
                or meta.get("radiological_confirmation") is not False
                or types or np.any(mask)):
            raise DatasetContractViolation(f"Invalid unconfirmed control contract in {path}")
    elif not types or not np.any(mask == 1):
        raise DatasetContractViolation(f"Labeled lesion requires tumor type and nonempty binary mask in {path}")
    return arr, meta, digest.hexdigest(), npz_sha256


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
            _, meta, digest, _ = _read_roi(npz_p)
            patient_id = meta.get("patient_id", meta.get("case_id"))
            patient_key = _patient_key(patient_id, meta.get("source_dataset"))
            if self.split_name in {"train", "val"} and (
                patient_key in NONTRAIN_VS_CASES
                or patient_key in QUARANTINED_BRATS_EVAL_CASES
                or meta.get("status") == "PILOT_DEV_FIXTURE_NOT_FOR_TRAINING"
                or meta.get("usable_for_training") is False
            ):
                raise DatasetContractViolation(f"Quarantined case in {self.split_name}: {patient_id}")
            tumor_type = meta.get("tumor_type", meta.get("disease_class")).strip().lower()
            label = CLASS_NAME_TO_LABEL[tumor_type]

            self.records.append({
                "npz_path": npz_p,
                "patient_id": patient_id,
                "patient_key": patient_key,
                "tumor_type": tumor_type,
                "label": label,
                "metadata": meta,
                "digest": digest,
            })

    def __len__(self) -> int:
        return len(self.records)

    def __getitem__(self, idx: int) -> tuple[np.ndarray, int, dict[str, Any]]:
        rec = self.records[idx]
        arr, meta, digest, _ = _read_roi(rec["npz_path"])
        if digest != rec["digest"]:
            raise DatasetContractViolation(f"ROI or metadata changed since validation: {rec['npz_path']}")
        return arr, rec["label"], meta

    @property
    def patient_ids(self) -> set[str]:
        return {r["patient_key"] for r in self.records}


def verify_patient_level_split(
    train_paths: list[Path | str],
    val_paths: list[Path | str],
) -> dict[str, Any]:
    """Verify documented source-scoped patient separation between train and val.

    Enforces:
    1. Zero known patient ID overlap between train and validation.
    2. Zero leakage from quarantined benchmark and evaluation cases.

    Unknown cross-source duplicate patients require a separate deduplication audit.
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
