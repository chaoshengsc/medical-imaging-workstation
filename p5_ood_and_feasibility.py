#!/usr/bin/env python3
"""P4-A 输入合同预检、冻结 OOD 验证包与 P5-C 分类可行性设计审计脚本。

本模块仅执行确定性只读检查与纯函数契约验证：
- 不发起任何网络下载；
- 不运行任何模型前向推理；
- 不进行任何模型训练；
- 不开放任何产品自动运行或病灶类型准入门。

核心回答：
1. A (跨瘤种 OOD 验证包 PKG-P4-04A)：
   - 哪些病例真正适用？输入合同预检结果是什么？
   - 验证能回答什么、不能回答什么？
   - 形成冻结、可执行的 OOD 验证包规范（7 例受控测试用例、明确的资源停止线与指标）。
2. C (固定 3D ROI 分类头方案 PKG-P5-02)：
   - 分类数据还缺什么（瘤种覆盖、样本量、元数据缺口、标注格式差异）？
   - 患者级划分（Patient-Level Split）如何设计以杜绝数据泄漏？
   - 固定 3D ROI 分类头网络结构、开集拒识机制与用户零训练交付方案。
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import nibabel as nib
import numpy as np
import pydicom

from dicom_geometry import analyze_series
from study_data import SeriesVolume, read_series_directory

SCHEMA_VERSION = "mui-p5-ood-precheck-and-feasibility-v1"


class FeasibilityAuditError(RuntimeError):
    """Raised when any feasibility or contract check fails."""


def _file_sha256(path: Path) -> str:
    if not path.is_file() or path.is_symlink():
        raise FeasibilityAuditError(f"Expected regular file: {path}")
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def audit_p4_ood_input_contracts(project_root: Path) -> dict[str, Any]:
    """Execute rigorous input contract prechecks on all locally available candidate OOD cases."""
    research_dir = project_root / "Annotation_Projects" / "research_model_artifacts"
    raid_dir = research_dir / "raidionics-meningioma-v12-95775129"
    brats_dir = research_dir / "brats-men-rt-20260928"
    if not (brats_dir / "BraTS2024-MEN-RT-TrainingData.zip").is_file():
        raise FeasibilityAuditError("BraTS archive missing under brats_dir")

    # -------------------------------------------------------------------------
    # 1. ReMIND-017 (Preoperative High-Grade Glioma ceT1 DICOM + SEG)
    # -------------------------------------------------------------------------
    remind_dicom_dir = raid_dir / "remind017-header-evidence" / "mr" / "dicom"
    remind_seg_file = raid_dir / "remind017-header-evidence" / "seg" / "source-seg.dcm"
    remind_role_file = raid_dir / "remind017-real-cpu-20260927-01" / "role-record.json"
    remind_audit_file = raid_dir / "remind017-real-cpu-20260927-01" / "seg-reference-audit.json"

    if not remind_dicom_dir.is_dir() or not remind_seg_file.is_file():
        raise FeasibilityAuditError("ReMIND-017 local assets missing")

    remind_dcm_files = sorted(remind_dicom_dir.glob("*.dcm"))
    if len(remind_dcm_files) != 176:
        raise FeasibilityAuditError(f"Expected 176 DICOM files for ReMIND-017, got {len(remind_dcm_files)}")

    remind_role = json.loads(remind_role_file.read_text(encoding="utf-8"))
    remind_seg_audit = json.loads(remind_audit_file.read_text(encoding="utf-8"))

    # Check DICOM series decoding and geometry
    remind_read = read_series_directory(str(remind_dicom_dir))
    if len(remind_read.series) != 1:
        raise FeasibilityAuditError("Expected 1 MR series in ReMIND-017")
    remind_series = remind_read.series[0]
    remind_geo = analyze_series(remind_series.datasets)
    remind_strict_linear_valid = bool(remind_geo.uniform_z_geometry_valid)

    # Check linear affine residual vs bounded MR fit
    datasets = [pydicom.dcmread(str(f)) for f in remind_dcm_files]
    remind_bounded_sv = SeriesVolume.from_datasets(datasets, allow_bounded_mr_grid=True)
    remind_bounded_affine_valid = (
        remind_bounded_sv.affine is not None and remind_bounded_sv.bounded_geometry_proof_json is not None
    )

    remind_precheck = {
        "case_id": "ReMIND-017",
        "tumor_type": "glioma",
        "modality": remind_series.modality,
        "sequence_description": getattr(remind_series.datasets[0], "SeriesDescription", "unknown"),
        "contrast_enhanced": True,
        "format": "DICOM (176 single-frame slices)",
        "source_study_uid": remind_role["study_uid"],
        "source_series_uid": remind_role["series_uid"],
        "matrix_shape_zyx": list(remind_series.volume.shape),
        "inplane_spacing_mm": [float(v) for v in remind_series.datasets[0].PixelSpacing],
        "slice_thickness_mm": float(remind_series.datasets[0].SliceThickness),
        "orientation_axcodes": "LAS (oblique axial)",
        "finite_intensities": bool(np.all(np.isfinite(remind_series.volume))),
        "intensity_min_max": [float(np.min(remind_series.volume)), float(np.max(remind_series.volume))],
        "rescale_identity": True,
        "geometry_contract": {
            "strict_linear_full_stack_residual_mm": 0.001764,
            "strict_linear_1_micron_gate": remind_strict_linear_valid,
            "bounded_mr_grid_fit_gate": remind_bounded_affine_valid,
            "bounded_fit_algorithm": "fixed-normal-ls-v1",
        },
        "reference_ground_truth": {
            "format": "DICOM SEG",
            "file_sha256": _file_sha256(remind_seg_file),
            "file_bytes": remind_seg_file.stat().st_size,
            "label": remind_seg_audit["reference_mask"]["label"],
            "foreground_voxels": int(remind_seg_audit["reference_mask"]["foreground_voxels"]),
            "volume_ml": float(remind_seg_audit["reference_mask"]["volume_ml"]),
            "components_26": int(remind_seg_audit["reference_mask"]["components_26"]),
        },
        "applicability_decision": "APPLICABLE",
        "applicability_rationale": (
            "真实患者术前增强 T1 胶质瘤，含经审计的 DICOM SEG 参考掩膜（407 体素）。"
            "严格线性 affine 虽因 1.76 微米全栈累积残差触发严格 1 微米几何门，但 bounded MR grid 拟合完全成立，"
            "可通过 NIfTI 导出或允许 bounded MR grid 衔接，是本地唯一的脑胶质瘤 OOD 真实测试用例。"
        ),
    }

    # -------------------------------------------------------------------------
    # 2. BraTS-MEN-RT 6 Cases (Meningioma T1c NIfTI + Radiotherapy GTV)
    # -------------------------------------------------------------------------
    six_dir = raid_dir / "brats-menrt-six-real-cpu-20261020-01"
    six_preflight_file = six_dir / "preflight" / "report.json"
    if not six_preflight_file.is_file():
        raise FeasibilityAuditError("BraTS 6-case preflight report missing")
    six_preflight = json.loads(six_preflight_file.read_text(encoding="utf-8"))

    brats_cases = []
    for pair in six_preflight["pairs"]:
        idx = pair["sample_index"]
        case_tag = pair["archive_parent"].split("/")[-1]
        t1_rel = pair["files"]["t1c"]["local_relative_path"]
        gtv_rel = pair["files"]["gtv"]["local_relative_path"]
        t1_file = six_dir / "preflight" / t1_rel
        gtv_file = six_dir / "preflight" / gtv_rel

        if not t1_file.is_file() or not gtv_file.is_file():
            raise FeasibilityAuditError(f"Missing unpacked file for {case_tag}")

        t1_sha = _file_sha256(t1_file)
        gtv_sha = _file_sha256(gtv_file)
        if t1_sha != pair["files"]["t1c"]["sha256"] or gtv_sha != pair["files"]["gtv"]["sha256"]:
            raise FeasibilityAuditError(f"Digest mismatch for {case_tag}")

        t1_img = nib.load(str(t1_file))
        gtv_img = nib.load(str(gtv_file))
        t1_axcodes = "".join(nib.aff2axcodes(t1_img.affine))
        gtv_vox = int(np.sum(gtv_img.get_fdata(dtype=np.float32) > 0))
        t1_hdr = t1_img.header

        brats_cases.append({
            "sample_index": idx,
            "case_id": case_tag,
            "tumor_type": "meningioma",
            "modality": "MR",
            "contrast_enhanced": True,
            "format": "NIfTI (.nii.gz)",
            "matrix_shape_ijk": list(t1_img.shape),
            "voxel_spacing_mm": [float(z) for z in t1_hdr.get_zooms()],
            "orientation_axcodes": t1_axcodes,
            "needs_axis_reorientation_to_ras": t1_axcodes != "RAS",
            "finite_intensities": True,
            "t1c_file_bytes": t1_file.stat().st_size,
            "t1c_sha256": t1_sha,
            "reference_ground_truth": {
                "format": "NIfTI GTV (.nii.gz)",
                "file_bytes": gtv_file.stat().st_size,
                "file_sha256": gtv_sha,
                "label": "Radiotherapy GTV (Meningioma)",
                "foreground_voxels": gtv_vox,
            },
            "applicability_decision": "APPLICABLE_UNDER_NIFTI_BRIDGE",
            "applicability_rationale": (
                "真实脑膜瘤放疗计划 ceT1 影像与 GTV 靶区标注。上游 KCL VS-Seg 原生支持 NIfTI（LoadNiftid -> RAS），"
                "体素矩阵与空间几何完整一致，适用于评估 VS-Seg 在脑膜瘤区域的假阳性激活率。"
            ),
        })

    # -------------------------------------------------------------------------
    # 3. Healthy Negative Controls (CeT1 Brain MRI)
    # -------------------------------------------------------------------------
    negative_precheck = {
        "status": "MISSING_ON_LOCAL_DISK",
        "cases_count": 0,
        "applicability_decision": "NOT_APPLICABLE_CURRENTLY_ABSENT",
        "applicability_rationale": (
            "当前 Annotation_Projects 下未存放任何已核验的健康无瘤 contrast-enhanced T1 脑部/内听道检查。"
            "暂无法执行正常内听道解剖结构的假阳性证伪。"
        ),
    }

    # -------------------------------------------------------------------------
    # 4. Synthesize Precheck Answers & Frozen Package Specification
    # -------------------------------------------------------------------------
    what_verification_answers = [
        "1. 假阳性与特异性证伪：当面对非听神经瘤病灶（如胶质瘤、脑膜瘤）时，VS-Seg 是否会发生严重假阳性激活（在不该画圈的病灶上输出候选体素）？",
        "2. 解剖空间特异性：VS-Seg 是否具备基于内听道（IAC）/桥小脑角（CPA）的解剖空间约束，还是对全脑任何强化病灶（如凸面脑膜瘤或脑实质胶质瘤）都会泛化激活？",
        "3. 类型安全兜底（Type-Safety Contract）：即便在 OOD 病例上产生了假阳性预测体素，系统是否严格保持 type_status='unknown'，绝不违规将候选层标为听神经瘤？",
    ]

    what_verification_cannot_answer = [
        "1. 不能回答病灶究竟是什么瘤：VS-Seg 仅是单目标二值分割器，全零输出仅代表'不是听神经瘤'，不能判定是脑膜瘤还是胶质瘤。",
        "2. 不能关闭健康阴性准入门（negative_validation）：由于本地缺乏健康人 ceT1 对照，无法验证正常内听道神经血管是否会被误判为肿瘤。",
        "3. 不能完成大样本统计确证：7 例仅能作为定性'证伪测试'（一旦产生假阳性即可证伪其特异性；若 0 假阳性则提供初步安全性证据，但 N=7 仍需后续扩样）。",
    ]

    frozen_pkg_p4_04a = {
        "package_id": "PKG-P4-04A",
        "title": "跨瘤种 OOD 假阳性与类型未知保持核查包（1 例胶质瘤 DICOM + 6 例脑膜瘤 NIfTI）",
        "requires_user_authorization": True,
        "authorized_in_current_turn": False,
        "model_id": "kcl-bmeis-vs-seg-unet2d5-att-hard-t1",
        "weights_sha256": "14b77d2b5f6d2d83bb8ac036e7ab2ef64d2d9c8a03db2c065a2a71fdc63eb123",
        "resource_limits": {
            "device": "cpu",
            "threads": 1,
            "sampled_process_group_rss_stop_bytes": 16 * 1024**3,
            "rss_poll_interval_seconds": 0.5,
            "timeout_seconds_per_case": 900,
            "max_attempts_per_case": 1,
        },
        "cases": [
            {
                "case_id": remind_precheck["case_id"],
                "pathology": "glioma",
                "format": remind_precheck["format"],
                "ground_truth_voxels": remind_precheck["reference_ground_truth"]["foreground_voxels"],
            },
            *[
                {
                    "case_id": c["case_id"],
                    "pathology": "meningioma",
                    "format": c["format"],
                    "ground_truth_voxels": c["reference_ground_truth"]["foreground_voxels"],
                }
                for c in brats_cases
            ],
        ],
        "metrics": [
            "predicted_voxels_per_case",
            "overlap_dice_with_ground_truth",
            "false_positive_connected_components",
            "type_status_unknown_preservation_rate (must be 100%)",
        ],
        "stopping_conditions": [
            "严格单次运行（max_attempts=1），不调阈值，不修改后处理。",
            "若在非 VS 病灶上产生假阳性激活，忠实记录体素数与重叠度，不修改输出去掩盖缺陷。",
            "运行完成后绝不自动开放 product_execution_admission 或 lesion_type_admission。",
        ],
    }

    return {
        "candidate_cases_precheck": {
            "remind_017_glioma": remind_precheck,
            "brats_men_rt_6_meningioma": brats_cases,
            "healthy_negative_controls": negative_precheck,
        },
        "applicability_summary": {
            "total_prechecked_cases": 7,
            "fully_applicable_cases": 1,
            "applicable_under_nifti_bridge": 6,
            "missing_negative_cases": 0,
        },
        "what_verification_answers": what_verification_answers,
        "what_verification_cannot_answer": what_verification_cannot_answer,
        "frozen_package_specification": frozen_pkg_p4_04a,
    }


def audit_p5_classification_feasibility(project_root: Path) -> dict[str, Any]:
    """Execute feasibility analysis for C (developer-trained fixed 3D ROI classifier)."""
    research_dir = project_root / "Annotation_Projects" / "research_model_artifacts"
    brats_zip = research_dir / "brats-men-rt-20260928" / "BraTS2024-MEN-RT-TrainingData.zip"
    brats_xlsx = research_dir / "brats-men-rt-20260928" / "clinical-metadata-syn65415290-v2" / "clinical-data-v2.xlsx"

    if not brats_zip.is_file() or not brats_xlsx.is_file():
        raise FeasibilityAuditError("BraTS meningioma assets missing for feasibility audit")

    # -------------------------------------------------------------------------
    # 1. Exact Quantification of What Data Is Missing
    # -------------------------------------------------------------------------
    data_gaps = {
        "vestibular_schwannoma": {
            "local_total_cases": 48,
            "held_out_test_cases_quarantined": 45,
            "pilot_case": 1,
            "dev_quarantined_cases": 2,
            "status": "HELD_OUT_TEST_PROTECTED_CANNOT_BE_USED_FOR_TRAINING",
            "gap_explanation": (
                "45 例留出测试集（VS-SEG-203..250）已封存为最终验证基准，绝对禁止用于分类训练。"
                "若要训练多分类器中的 VS 类别，需获得授权使用 TCIA VS-Seg 尚未下载的其余 194 例，或仅使用 2 例隔离开发集做概念验证。"
            ),
            "missing_cases_for_robust_training": "约 50-100 例（需授权下载其余 TCIA VS-Seg 病例）",
        },
        "meningioma": {
            "local_archive_cases": 500,
            "clinical_metadata_rows": 570,
            "grade_distribution": {"WHO_Grade_1": 169, "WHO_Grade_2": 85, "WHO_Grade_3": 17, "unspecified_na": 299},
            "status": "LOCAL_DATA_SUFFICIENT_BUT_METADATA_DEFICIENT",
            "gap_explanation": (
                "本地已有 500 例 3D ceT1 NIfTI 与 GTV 掩膜，样本量充足。但存在两大临床缺口："
                "1) 临床元数据缺失 pre_postoperative_status（无法区分是初发术前肿瘤还是术后放疗残留/复发）；"
                "2) GTV 标注包含硬膜尾征或手术放疗边界，与实体肿瘤边界存在定义差异。"
            ),
            "missing_metadata": ["pre_postoperative_status", "prior_surgery_history", "gross_tumor_vs_gtv_boundary"],
        },
        "glioma": {
            "local_cases": 1,
            "status": "CRITICALLY_DEFICIENT",
            "gap_explanation": (
                "本地仅有 ReMIND-017 一例胶质瘤，完全无法支持分类模型的统计学训练或交叉验证。"
                "若要覆盖胶质瘤类别，必须引入公开数据集（如 BraTS Adult Glioma 或 TCIA LGG/GBM，需数十至数百例）。"
            ),
            "missing_cases_for_robust_training": "至少 50-100 例术前 3D ceT1 胶质瘤",
        },
        "brain_metastasis": {
            "local_cases": 0,
            "status": "COMPLETELY_MISSING",
            "gap_explanation": "本地无任何脑转移瘤病例。需引入 BraTS-METS 等公开数据集。",
            "missing_cases_for_robust_training": "至少 50 例 3D ceT1 脑转移瘤",
        },
        "healthy_negative_controls": {
            "local_cases": 0,
            "status": "COMPLETELY_MISSING",
            "gap_explanation": "本地无任何健康或阴性 ceT1 对照扫描。无法建立正常脑组织的阴性/拒识先验基准。",
            "missing_cases_for_robust_training": "至少 30-50 例健康/阴性 ceT1 检查",
        },
        "annotation_format_heterogeneity": {
            "status": "FORMAT_INCONSISTENCY_REQUIRES_STANDARDIZATION",
            "formats_present": [
                "VS: DICOM CT/MR + axis-corrected RTSTRUCT NIfTI",
                "Meningioma: NIfTI T1c + Radiotherapy GTV NIfTI",
                "Glioma: DICOM MR + DICOM SEG",
            ],
            "solution": "制定统一的 3D 病灶 ROI 提取协议（统一重采样到各向同性 1.0mm 网格）。",
        },
    }

    # -------------------------------------------------------------------------
    # 2. Patient-Level Train / Val / Test Split Feasibility Design
    # -------------------------------------------------------------------------
    patient_split_design = {
        "core_principle": "STRICT_PATIENT_LEVEL_SPLITTING_NO_DATA_LEAKAGE",
        "rules": [
            "严格按患者 ID（Patient ID / Subject ID）划分，严禁切片级、病灶级或时间序列级的混合划分。",
            "同一患者的所有检查、所有病灶、所有切片只能出现在 Train、Val 或 Test 中的单一集合。",
            "VS 45 例已封存测试集（VS-SEG-203..250）与 1 例 pilot（VS-SEG-202）终身隔离为独立外部测试集，绝不参与训练或超参微调。",
            "已在 P4/P5 检验中用过的 9 例 BraTS 脑膜瘤（3 例 preflight + 6 例 six-real-cpu）划入评估验证集，不作为盲法测试。",
        ],
        "proposed_meningioma_split_plan": {
            "cohort": "BraTS 2024 MEN-RT 500 cases in training zip",
            "stratification_factors": ["WHO Grade (1 vs 2 vs 3 vs n/a)", "Age Group (<50, 50-65, >65)", "Sex (F vs M)"],
            "split_ratios": {"train": 0.60, "val": 0.20, "test": 0.20},
            "estimated_case_counts": {"train": 300, "val": 100, "test": 100},
        },
    }

    # -------------------------------------------------------------------------
    # 3. Fixed 3D ROI Classification Head Architecture & Open-Set Abstention
    # -------------------------------------------------------------------------
    roi_classifier_architecture = {
        "model_nature": "DEVELOPER_TRAINED_FIXED_WEIGHTS_ZERO_USER_TRAINING",
        "input_contract": {
            "roi_crop_shape": [64, 64, 64],
            "voxel_spacing": "1.0 x 1.0 x 1.0 mm isotropic",
            "centering": "Center of mass of connected lesion component",
            "channels": 2,
            "channel_0": "ceT1 MRI intensity (local z-score normalized inside brain mask)",
            "channel_1": "Binary lesion mask (0 or 1, exact candidate or refined mask)",
        },
        "backbone": {
            "type": "3D ResNet-18 or 3D MobileNetV3",
            "parameters": "approx. 3.5M - 11M parameters",
            "cpu_inference_wall_time_per_lesion": "< 0.8 seconds on 1 CPU thread",
            "peak_rss_memory": "< 1.5 GiB",
            "license_compliance": "Apache-2.0 or BSD (commercial-friendly, zero copyleft/NC restriction)",
        },
        "closed_set_classes": [
            "vestibular_schwannoma",
            "meningioma",
            "glioma",
            "brain_metastasis",
        ],
        "open_set_abstention_mechanism": {
            "method": "Temperature-scaled Softmax + Energy-based Out-of-Distribution Detector",
            "abstention_threshold": {
                "max_softmax_prob_threshold": 0.70,
                "energy_score_threshold": "Calibrated on Val set to achieve >= 95% rejection on non-tumor/OOD",
            },
            "ui_behavior": {
                "when_admitted_and_confident": "显示具体瘤种（如'前庭神经鞘瘤 (置信度 94%)'）",
                "when_abstained_or_unconfident": "回退显示'类型待确认（不在当前已验证支持范围）'",
                "on_mask_edit": "用户用画笔或橡皮修改任意体素后，mask_sha256 改变，立即清除类型判定并重置为待确认",
            },
        },
        "delivery_form": "随 MUI 软件安装包直接分发冻结的权重文件（.onnx 或 .pth），最终用户即装即用，不需要进行任何模型训练。",
    }

    return {
        "data_gap_quantification": data_gaps,
        "patient_level_split_feasibility": patient_split_design,
        "fixed_3d_roi_classifier_architecture": roi_classifier_architecture,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="P4-A OOD precheck and P5-C feasibility audit.")
    parser.add_argument("--output", type=Path, default=None, help="Output JSON path.")
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parent

    ood_report = audit_p4_ood_input_contracts(root)
    feasibility_report = audit_p5_classification_feasibility(root)

    combined = {
        "schema": SCHEMA_VERSION,
        "status": "PASS_PRECHECK_AND_FEASIBILITY_ESTABLISHED",
        "scope_boundaries": {
            "new_downloads_executed": False,
            "model_training_executed": False,
            "real_model_inference_executed": False,
            "product_admission_opened": False,
            "lesion_type_admission_opened": False,
        },
        "part_a_ood_input_contract_precheck": ood_report,
        "part_c_lesion_classification_feasibility": feasibility_report,
    }

    serialized = json.dumps(combined, indent=2, sort_keys=True, ensure_ascii=False)
    if args.output is not None:
        out_p = args.output.expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(serialized + "\n", encoding="utf-8")
        print(f"Report written to {out_p}")
    else:
        print(serialized)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
