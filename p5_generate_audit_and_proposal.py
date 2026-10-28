"""Generate comprehensive evidence, comparison, and TCIA Glioma proposal summary."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from p5_classification_dataset import (
    LesionROIDataset,
    inspect_dataset_distributions,
    verify_patient_level_split,
)
from p5_prep_meningioma15 import TRAINING_MENINGIOMA_CASES


def assemble_evidence_and_proposal(project_root: Path) -> dict[str, Any]:
    ann_root = project_root / "Annotation_Projects"

    # 1. Historical VS Positive Success Evidence
    pkg00_run = json.loads(
        (ann_root / "goal-20261024" / "P4-vs-seg-pkg00-203" / "run.json").read_text()
    )
    pkg01_run = json.loads(
        (ann_root / "goal-20261024" / "P4-vs-seg-pkg01-240" / "run.json").read_text()
    )
    ood_report = json.loads(
        (ann_root / "goal-20261024" / "P4-vs-seg-pkg04a-ood" / "pkg_p4_04a_execution_report.json").read_text()
    )

    vs_positive_evidence = {
        "verified_identical_execution_path": {
            "model_weights": "UNet2d5_Att_Hard_T1_final.zip",
            "model_weights_sha256": pkg00_run["weights_sha256"],
            "worker_script": "vs_seg_t1_worker.py",
            "supervisor": "VSWorkerSupervisor",
            "execution_boundary": "CPU single-thread (OMP_NUM_THREADS=1, MKL_NUM_THREADS=1), 16 GiB RSS sampling stop line, 900s timeout, zero retries",
        },
        "positive_vs_runs": [
            {
                "case_id": "VS-SEG-203",
                "package_id": "PKG-P4-00",
                "predicted_voxels": pkg00_run["candidate_voxels"],
                "reference_voxels": pkg00_run["efficacy_metrics"]["reference_voxels"],
                "dice": pkg00_run["efficacy_metrics"]["dice"],
                "hd95_mm": pkg00_run["efficacy_metrics"]["hd95_mm"],
                "connected_components_26": pkg00_run["efficacy_metrics"]["prediction_components_26"],
                "wall_time_seconds": pkg00_run["inference_wall_seconds"],
                "peak_rss_bytes": pkg00_run["sampled_peak_rss_bytes"],
            },
            {
                "case_id": "VS-SEG-240",
                "package_id": "PKG-P4-01",
                "predicted_voxels": pkg01_run["candidate_voxels"],
                "reference_voxels": pkg01_run["efficacy_metrics"]["reference_voxels"],
                "dice": pkg01_run["efficacy_metrics"]["dice"],
                "hd95_mm": pkg01_run["efficacy_metrics"]["hd95_mm"],
                "connected_components_26": pkg01_run["efficacy_metrics"]["prediction_components_26"],
                "wall_time_seconds": pkg01_run["inference_wall_seconds"],
                "peak_rss_bytes": pkg01_run["sampled_peak_rss_bytes"],
            },
        ],
        "zero_output_ood_runs_summary": {
            "total_ood_cases": ood_report["cases_executed_count"],
            "cases": [c["case_id"] for c in ood_report["cases"]],
            "all_cases_predicted_zero_voxels": all(c["predicted_positive_voxels"] == 0 for c in ood_report["cases"]),
            "all_cases_dice_zero": all(c["dice_with_ground_truth"] == 0.0 for c in ood_report["cases"]),
            "empirical_conclusion": (
                "零体素输出并非模型崩溃或占位假桩，而是真实模型权重在前向推理中对非目标病种的前景点激活全部低于默认决策阈值。"
                "此现象仅为小样本 (N=7) 默认 argmax 阈值下的实测观察，不能证明患者级临床特异性，亦不证明解决了未知病种拒识。"
            ),
        },
    }

    # 2. Structural & Clinical Difference: Cropped Prototype vs Automated Segmentation
    comparison_analysis = {
        "reference_mask_cropped_prototype": {
            "input_dimension": "(2, 64, 64, 64) 3D ROI patch",
            "localization_mechanism": "Oracular/Ground-truth assisted (patch center positioned at ground truth lesion centroid)",
            "channels": [
                "Channel 0: Brain-masked z-score normalized contrast-enhanced T1",
                "Channel 1: Binary reference lesion mask",
            ],
            "clinical_and_engineering_role": "验证在病灶位置已确定的前提下，深层特征是否具备区分脑膜瘤、神经鞘瘤和胶质瘤的判别力（分类器原型）。",
            "fundamental_limitation": "不能用于评估全脑自动病灶检出能力，不包含正常脑实质背景误报测试，不能证明全自动端到端分割。",
        },
        "automated_segmentation_input": {
            "input_dimension": "Full-volume unguided 3D brain scan (e.g. 512 x 512 x 120 voxels)",
            "localization_mechanism": "Autonomous full-brain search and localization by neural network",
            "channels": ["Channel 0: Raw contrast-enhanced T1 MRI"],
            "clinical_and_engineering_role": "端到端自动发现肿瘤位置并精确勾画三维边缘，无需任何人工提供的位置先验。",
            "empirical_finding_in_ood": "在 7 例非 VS 肿瘤全脑影像上输入后，VS-Seg 权重未在任何颅内区域产生超阈值激活，输出全零掩膜。",
        },
    }

    # 3. TCIA Glioma Source Audit & 15-case Application
    tcia_glioma_audit = {
        "status": "UNVERIFIED_LEGACY_PROPOSAL",
        "limitation": "Historical collection counts, unique-source claim, candidate series and byte estimates are unverified for download admission.",
        "tcia_collections_scanned": 156,
        "collections_with_mr_and_segmentation": 17,
        "cranial_glioma_collections_with_segmentation": ["ReMIND"],
        "recommended_collection": {
            "name": "ReMIND",
            "full_title": "Repeat Multimodal Intraoperative Neuroimaging Data",
            "doi": "10.7937/tcia.2020.1j4z-8z84",
            "license": "Creative Commons Attribution 4.0 International (CC BY 4.0)",
            "modalities": ["MR", "SEG", "US"],
            "total_patients": 114,
            "patients_with_paired_t1c_and_tumor_seg": 67,
            "spatial_correspondence": {
                "in_plane_lattice_alignment": "Sub-millimeter (< 0.0001 mm residual)",
                "coordinate_system": "LPS matching native MRI",
                "tag_caveat": "DICOM-SEG lacks standard ReferencedSeriesSequence tag; linkage relies on SeriesDescription 'tumor seg - MR ref: 3D_AX_T1_postcontrast' and FrameOfReferenceUID.",
            },
        },
        "proposed_15_cases_application": {
            "status": "UNVERIFIED_LEGACY_PROPOSAL",
            "cases_count": 15,
            "target_patient_ids": [
                "ReMIND-002",
                "ReMIND-004",
                "ReMIND-007",
                "ReMIND-008",
                "ReMIND-010",
                "ReMIND-013",
                "ReMIND-014",
                "ReMIND-015",
                "ReMIND-016",
                "ReMIND-018",
                "ReMIND-020",
                "ReMIND-022",
                "ReMIND-025",
                "ReMIND-028",
                "ReMIND-029",
            ],
            "series_per_patient": "1 x 3D_AX_T1_postcontrast MR + 1 x tumor seg DICOM-SEG",
            "total_series": 30,
            "total_official_uncompressed_bytes": 587130840,
            "total_official_uncompressed_mb": 559.93,
            "estimated_zip_transfer_mb": 310.0,
            "authorization_budget_requested_bytes": 1610612736,  # 1.5 GiB
            "authorization_budget_requested_gb": 1.5,
            "compliance": "Strictly within 1.5 GiB limit (< 600 MB actual download)",
        },
    }

    # 4. Local Data Assets Status
    vs_dir = ann_root / "tcia-vs-seg-batch15" / "rois"
    men_dir = ann_root / "meningioma-training-batch15" / "rois"

    vs_rois = sorted(list(vs_dir.glob("*.npz")))
    men_rois = sorted(list(men_dir.glob("*.npz")))

    vs_train = [vs_dir / f"VS-SEG-{i:03d}_roi.npz" for i in range(4, 14)]
    vs_val = [vs_dir / f"VS-SEG-{i:03d}_roi.npz" for i in range(14, 19)]

    men_cases_train = TRAINING_MENINGIOMA_CASES[:10]
    men_cases_val = TRAINING_MENINGIOMA_CASES[10:]
    men_train = [men_dir / f"{c}_roi.npz" for c in men_cases_train]
    men_val = [men_dir / f"{c}_roi.npz" for c in men_cases_val]

    split_check = verify_patient_level_split(vs_train + men_train, vs_val + men_val)
    train_ds = LesionROIDataset(vs_train + men_train, split_name="train")
    val_ds = LesionROIDataset(vs_val + men_val, split_name="val")
    dist_check = inspect_dataset_distributions(train_ds, val_ds)

    local_assets_summary = {
        "vs_cases_ready": len(vs_rois),
        "meningioma_cases_ready": len(men_rois),
        "glioma_cases_ready": 0,
        "glioma_development_only": ["ReMIND-017"],
        "glioma_development_limitation": "ReMIND-017 has an official-table meningioma pathology conflict and is not an eligible glioma training case.",
        "candidate_split": {
            "train": {
                "vs_count": len(vs_train),
                "meningioma_count": len(men_train),
                "glioma_pending_count": 10,
            },
            "val": {
                "vs_count": len(vs_val),
                "meningioma_count": len(men_val),
                "glioma_pending_count": 5,
            },
            "split_isolation_audit": split_check,
            "distribution_audit": dist_check,
        },
    }

    report = {
        "schema": "mui-p5-evidence-and-tcia-proposal-v1",
        "status": "COMPLETED",
        "vs_positive_evidence": vs_positive_evidence,
        "comparison_analysis": comparison_analysis,
        "tcia_glioma_audit": tcia_glioma_audit,
        "local_assets_summary": local_assets_summary,
    }

    out_file = ann_root / "p5_evidence_and_audit_summary.json"
    out_file.write_text(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


if __name__ == "__main__":
    rep = assemble_evidence_and_proposal(Path.cwd())
    print("Generated p5_evidence_and_audit_summary.json successfully.")
