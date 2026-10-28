"""Freeze the fixed, reference-mask-assisted research cohort; never train a model."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path

from p5_classification_dataset import LesionROIDataset, verify_patient_level_split
from p5_prep_meningioma15 import TRAINING_MENINGIOMA_CASES
from p5_remind_batch import PATIENTS, validate_cached_manifest


def freeze_cohort(root: Path) -> dict:
    assets = root / "Annotation_Projects"
    remind_root = assets / "remind-glioma-batch15"
    manifest = json.loads((remind_root / "manifest.json").read_text())
    # At this stage all pinned public metadata must already exist locally.
    required = ("clinical.xlsx", "getSeries-MR.json", "getSeries-SEG.json")
    if not all((remind_root / "metadata" / name).is_file() for name in required):
        raise ValueError("Missing local metadata; freezing must not initiate downloads")
    validate_cached_manifest(manifest, remind_root)
    summary = json.loads((remind_root / "roi_extraction_summary.json").read_text())
    if summary.get("exported") != 15 or summary.get("failed") != 0:
        raise ValueError("ReMIND ROI export is incomplete")
    groups = [
        [assets / "tcia-vs-seg-batch15" / "rois" / f"VS-SEG-{i:03d}_roi.npz"
         for i in range(4, 19)],
        [assets / "meningioma-training-batch15" / "rois" / f"{p}_roi.npz"
         for p in TRAINING_MENINGIOMA_CASES],
        [remind_root / "rois" / f"{p}_roi.npz" for p in PATIENTS],
    ]
    train = [p for group in groups for p in group[:10]]
    validation = [p for group in groups for p in group[10:]]
    expected_labels = {p: label for label, group in enumerate(groups) for p in group}
    clinical_cases = {c["patient_id"]: c for c in manifest["cases"]}
    audit = verify_patient_level_split(train, validation)
    if audit["train_patients_count"] != 30 or audit["val_patients_count"] != 15:
        raise ValueError("Fixed cohort requires 30 unique training and 15 unique validation patients")
    records = []
    source_labels: dict[str, set[int]] = {}
    for split, paths in (("train", train), ("validation", validation)):
        dataset = LesionROIDataset(paths, "train" if split == "train" else "val")
        for i, record in enumerate(dataset.records):
            _, label, metadata = dataset[i]
            path = record["npz_path"]
            if record["patient_id"] != path.stem.removesuffix("_roi"):
                raise ValueError("ROI patient disagrees with fixed patient filename")
            if label != expected_labels[path]:
                raise ValueError("ROI label disagrees with its fixed source cohort")
            if label == 2:
                case = clinical_cases[record["patient_id"]]
                if (metadata.get("histopathology") != case["histopathology"]
                        or metadata.get("clinical_sha256") != manifest["clinical_sha256"]):
                    raise ValueError("ROI pathology disagrees with pinned clinical evidence")
                series = {s["modality"]: s["series_instance_uid"] for s in case["series"]}
                if (metadata.get("who_grade") != case["who_grade"]
                        or metadata.get("mr_series_uid") != series["MR"]
                        or metadata.get("seg_series_uid") != series["SEG"]):
                    raise ValueError("ROI clinical/series identity disagrees with pinned manifest")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != record["digest"]:
                raise ValueError("ROI changed during freezing or lacks embedded metadata")
            source = metadata["source_dataset"]
            if split == "train":
                source_labels.setdefault(source, set()).add(label)
            records.append({
                "split": split, "path": str(path.relative_to(root)),
                "sha256": digest, "bytes": path.stat().st_size,
                "patient_id": record["patient_id"], "patient_key": record["patient_key"],
                "source_dataset": source, "label": label,
            })
    counts = Counter((r["split"], r["label"]) for r in records)
    if any(counts[(split, label)] != count
           for split, count in (("train", 10), ("validation", 5)) for label in range(3)):
        raise ValueError("Expected three classes with 10 train / 5 validation patients each")
    source_predictions = {k: next(iter(v)) for k, v in source_labels.items() if len(v) == 1}
    val_records = [r for r in records if r["split"] == "validation"]
    correct = sum(source_predictions.get(r["source_dataset"]) == r["label"] for r in val_records)
    result = {
        "schema": "mui-classification-prototype-cohort-v1",
        "stage": "data_prepared_not_trained", "split_audit": audit,
        "selection": "fixed patient lists, first 10 train / last 5 validation per class; no prediction-based selection",
        "reference_mask_assisted": True, "source_label_confounding": True,
        "source_only_baseline": {"correct": correct, "total": len(val_records),
                                 "meaning": "Source alone predicts these classes; this cohort cannot establish tumor-type generalization"},
        "unknown_rejection_implemented": False, "records": records,
    }
    destination = assets / "classification-prototype-45" / "cohort.json"
    payload = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if destination.exists() and destination.read_text() != payload:
        raise ValueError("Existing frozen cohort differs; review before replacing it")
    if not destination.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(".json.tmp")
        temporary.write_text(payload)
        temporary.replace(destination)
    return result


if __name__ == "__main__":
    cohort = freeze_cohort(Path(__file__).resolve().parent)
    print(json.dumps({"records": len(cohort["records"]),
                      "split_audit": cohort["split_audit"],
                      "source_only_baseline": cohort["source_only_baseline"]}))
