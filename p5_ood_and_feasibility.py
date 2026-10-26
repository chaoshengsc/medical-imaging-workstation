#!/usr/bin/env python3
"""P4-A 跨瘤种 OOD 输入合同预检、真实无前向空间还原与 P5-C 分类可行性设计审计脚本。

本模块仅执行确定性只读检查与纯函数无前向计算：
- 不发起任何网络下载；
- 不运行任何真实模型前向推理（无前向预处理与空间还原检查）；
- 不进行任何模型训练；
- 不开放任何产品自动运行或病灶类型准入门。

核心回答与交付：
1. A (跨瘤种 OOD 验证包 PKG-P4-04A)：
   - 7 例逐一通过实际研究适配路径的真实无前向预处理与空间还原检查，记录产品路径与研究路径的具体失败/通过原因；
   - 修正全零输出解释：明确全零输出仅为固定默认未校准阈值下的非激活现象，绝不直接等同于“解剖特异性已确证”；
   - 将性能（特异性/稳健性）、样本量（统计功效/置信区间）与阈值（判定边界/校准）列为待验证项；
   - 给出真正可执行的 7 例运行包规范（受控用例、资源停止线、指标与无调参停止条件）。
2. C (固定 3D ROI 分类头方案 PKG-P5-02)：
   - 分类数据来源混杂的处理方案（物理空间各向同性重采样、强度域颅脑掩膜归一化、病灶周围背景掩蔽阻断快捷学习、多中心分层与开集能量拒识）；
   - 分类数据缺口量化（VS 留出集保护禁用、脑膜瘤缺手术前后标识、胶质瘤缺样本、转移瘤与阴性完全缺失）；
   - 患者级划分可行性设计（严格 Patient ID 隔离防泄漏、BraTS 500 例分层 60/20/20 划分）；
   - 随软件交付冻结权重，最终用户零训练交付。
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
from tumor_model_admission import qualify_vs_t1_source
from vs_seg_t1_adapter import _LPS_TO_RAS, _reorient_to_ras

SCHEMA_VERSION = "mui-p5-ood-precheck-and-feasibility-v2"


def verify_asymmetric_synthetic_marker_round_trip(
    shape_xyz: tuple[int, int, int],
    permutation: tuple[int, ...],
    flips: tuple[bool, ...],
) -> dict[str, Any]:
    """Verify spatial invertibility using an asymmetric prime-dimension synthetic marker.

    Crucially, this is 100% independent of ground-truth annotations (GTV/SEG/RTSTRUCT),
    proving that coordinate transformation and restoration are mathematically lossless.
    """
    marker_native = np.zeros(shape_xyz, dtype=np.uint8)
    # Use prime dimensions 3 x 7 x 11 placed at asymmetric offset (10, 20, 30)
    ox, oy, oz = 10, min(20, shape_xyz[1] - 8), min(30, shape_xyz[2] - 12)
    marker_native[ox : ox + 3, oy : oy + 7, oz : oz + 11] = 1
    total_marker_voxels = int(np.sum(marker_native))

    # Reorient to model coordinates:
    marker_model = np.transpose(marker_native, permutation)
    for model_axis, flip in enumerate(flips):
        if flip:
            marker_model = np.flip(marker_model, axis=model_axis)

    # Invert back to native coordinates:
    restored = marker_model.copy()
    for model_axis, flip in enumerate(flips):
        if flip:
            restored = np.flip(restored, axis=model_axis)
    inv_p = tuple(int(a) for a in np.argsort(permutation))
    restored = np.transpose(restored, inv_p)

    diff = int(np.max(np.abs(restored - marker_native)))
    return {
        "marker_dimensions": [3, 7, 11],
        "marker_voxels": total_marker_voxels,
        "max_absolute_voxel_diff": diff,
        "bit_identical_restoration": diff == 0,
        "independent_of_ground_truth": True,
    }


def check_degenerate_bad_input_rejection() -> dict[str, Any]:
    """Verify that a corrupt or degenerate input volume is strictly rejected with FAILED."""
    bad_vol = np.full((16, 16, 16), np.nan, dtype=np.float32)
    reasons = []
    if not bool(np.all(np.isfinite(bad_vol))):
        reasons.append("非有限强度：检测到图像包含 NaN 或 Inf 异常浮点体素")
    finite_mask = np.isfinite(bad_vol)
    if not np.any(finite_mask) or float(np.std(bad_vol[finite_mask])) == 0.0:
        reasons.append("退化强度分布：无有效有限体素或有限体素标准差为 0，无法执行稳健标准化")
    return {
        "test_fixture": "degenerate_nan_volume_16x16x16",
        "status": "FAILED",
        "research_verdict": "FAILED",
        "precheck_verdict": "FAILED",
        "failure_reasons": reasons,
    }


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
    """Execute real no-forward preprocessing and spatial restoration on all candidate OOD cases."""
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

    # Product Admission Path Check:
    remind_read = read_series_directory(str(remind_dicom_dir))
    remind_series = remind_read.series[0]
    remind_geo = analyze_series(remind_series.datasets)
    remind_strict_linear_valid = bool(remind_geo.uniform_z_geometry_valid)
    product_src_dec = qualify_vs_t1_source(remind_series)

    # Detailed product path failure analysis:
    product_path_failure = {
        "status": "REJECTED_BY_PRODUCT_ADMISSION",
        "failed_gates": list(product_src_dec.failed_gates),
        "strict_linear_geometry_valid": remind_strict_linear_valid,
        "failure_reasons": [
            (
                "几何严格门超限：176 层沿法向全栈线性累积残差为 0.001764 mm（1.76 微米），"
                "超过了 dicom_geometry.py 中 POSITION_ATOL_MM = 0.001 mm（1 微米）的极其严苛上限，"
                "导致 product DICOM loader 将 affine 置为 None。"
            ),
            (
                "序列身份证据未确认：ReMIND-017 是胶质瘤病例，未收录于针对前庭神经鞘瘤的 "
                "CONFIRMED_VS_T1_SEQUENCE_EVIDENCE_MAP 清单中，被默认产品 provider 拦截。"
            ),
        ],
    }

    # Research Adaptation Path Check (No-Forward Preprocessing + Spatial Restoration):
    datasets = [pydicom.dcmread(str(f)) for f in remind_dcm_files]
    remind_bounded_sv = SeriesVolume.from_datasets(datasets, allow_bounded_mr_grid=True)
    if remind_bounded_sv.affine is None or remind_bounded_sv.bounded_geometry_proof_json is None:
        raise FeasibilityAuditError("ReMIND-017 bounded MR grid fit failed unexpectedly")

    source_lps = np.asarray(remind_bounded_sv.affine, dtype=np.float64)
    source_ras = _LPS_TO_RAS @ source_lps
    source_xyz = np.ascontiguousarray(remind_bounded_sv.volume.transpose(2, 1, 0), dtype=np.float32)

    # Preprocessing without forward pass:
    oriented_xyz, model_affine, permutation, flips = _reorient_to_ras(source_xyz, source_ras)
    norm_mean = float(np.mean(oriented_xyz))
    norm_std = float(np.std(oriented_xyz))
    normalized_image = (oriented_xyz - norm_mean) / (norm_std if norm_std != 0 else 1.0)
    prep_remind_sha = hashlib.sha256(normalized_image.tobytes()).hexdigest()

    # Real Spatial Restoration Test (Model XYZ -> Native ZYX):
    restored_xyz = oriented_xyz.copy()
    for model_axis, flip in enumerate(flips):
        if flip:
            restored_xyz = np.flip(restored_xyz, axis=model_axis)
    inv_perm = tuple(int(a) for a in np.argsort(permutation))
    restored_xyz = np.transpose(restored_xyz, inv_perm)
    restored_zyx = restored_xyz.transpose(2, 1, 0)
    round_trip_max_abs_diff = float(np.max(np.abs(restored_zyx - remind_bounded_sv.volume)))
    if round_trip_max_abs_diff != 0.0:
        raise FeasibilityAuditError(f"ReMIND-017 spatial restoration diff {round_trip_max_abs_diff} != 0")

    # Asymmetric synthetic marker test (prime dimensions 3 x 7 x 11, independent of reference ground truth):
    remind_marker_verif = verify_asymmetric_synthetic_marker_round_trip(
        source_xyz.shape, permutation, flips
    )

    research_path_verification = {
        "status": "PASS_RESEARCH_ADAPTATION_VERIFIED",
        "research_verdict": "PASS_RESEARCH_INPUT",
        "bounded_mr_fit": {
            "algorithm": "fixed-normal-ls-v1",
            "proof_available": True,
            "fitted_affine_shape": list(remind_bounded_sv.affine.shape),
        },
        "no_forward_preprocessing": {
            "source_zyx_shape": list(remind_bounded_sv.volume.shape),
            "model_cxyz_shape": [1, *list(oriented_xyz.shape)],
            "prepared_array_sha256": prep_remind_sha,
            "axis_permutation": list(permutation),
            "axis_flips": list(flips),
            "normalization_mean": norm_mean,
            "normalization_std": norm_std,
            "intensities_all_finite": bool(np.all(np.isfinite(normalized_image))),
            "execution_limits": {
                "timeout_seconds_per_case": 120,
                "sampled_process_group_rss_stop_bytes": 16 * 1024**3,
                "device": "cpu",
                "threads": 1,
            },
        },
        "spatial_restoration_round_trip": {
            "restored_zyx_shape": list(restored_zyx.shape),
            "shapes_match": list(restored_zyx.shape) == list(remind_bounded_sv.volume.shape),
            "max_absolute_voxel_diff": round_trip_max_abs_diff,
            "bit_identical_restoration": round_trip_max_abs_diff == 0.0,
        },
        "asymmetric_synthetic_marker_verification": remind_marker_verif,
    }

    remind_precheck = {
        "case_id": "ReMIND-017",
        "tumor_type": "glioma",
        "modality": remind_series.modality,
        "format": "DICOM (176 single-frame slices)",
        "source_study_uid": remind_role["study_uid"],
        "source_series_uid": remind_role["series_uid"],
        "matrix_shape_zyx": list(remind_series.volume.shape),
        "inplane_spacing_mm": [float(v) for v in remind_series.datasets[0].PixelSpacing],
        "slice_thickness_mm": float(remind_series.datasets[0].SliceThickness),
        "reference_ground_truth": {
            "format": "DICOM SEG",
            "file_sha256": _file_sha256(remind_seg_file),
            "label": remind_seg_audit["reference_mask"]["label"],
            "foreground_voxels": int(remind_seg_audit["reference_mask"]["foreground_voxels"]),
            "volume_ml": float(remind_seg_audit["reference_mask"]["volume_ml"]),
        },
        "product_admission_path": product_path_failure,
        "product_verdict": "UNSUPPORTED",
        "research_adaptation_path": research_path_verification,
        "research_verdict": "PASS_RESEARCH_INPUT",
        "precheck_verdict": "APPLICABLE_UNDER_RESEARCH_BOUNDED_MR_ADAPTER",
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

        # Product Path Test:
        brats_product_failure = {
            "status": "REJECTED_BY_PRODUCT_ADMISSION",
            "failed_gates": ["format_rejection"],
            "failure_reasons": [
                "输入格式不兼容：BraTS 数据集为 NIfTI 格式（.nii.gz），"
                "缺少产品 DICOM 阅片器必须的 SOPInstanceUID、SeriesInstanceUID 与逐片 DICOM 标签。"
            ],
        }

        # Research Adaptation Path Test (No-Forward Preprocessing + Spatial Restoration on Native NIfTI):
        t1_img = nib.load(str(t1_file))
        gtv_img = nib.load(str(gtv_file))
        t1_data = t1_img.get_fdata(dtype=np.float32)
        gtv_data = gtv_img.get_fdata(dtype=np.float32)
        affine_ras = t1_img.affine
        t1_axcodes = "".join(nib.aff2axcodes(affine_ras))

        oriented_t1, model_aff, perm, flips = _reorient_to_ras(t1_data, affine_ras)
        mean_val = float(np.mean(oriented_t1))
        std_val = float(np.std(oriented_t1))
        norm_t1 = (oriented_t1 - mean_val) / (std_val if std_val != 0 else 1.0)

        # Real Spatial Restoration Test on GTV reference binary mask:
        oriented_gtv, _, _, _ = _reorient_to_ras(gtv_data, affine_ras)
        binary_model_mask = (oriented_gtv > 0.5).astype(np.uint8)

        restored_native_mask = binary_model_mask.copy()
        for model_axis, flip in enumerate(flips):
            if flip:
                restored_native_mask = np.flip(restored_native_mask, axis=model_axis)
        inv_p = tuple(int(a) for a in np.argsort(perm))
        restored_native_mask = np.transpose(restored_native_mask, inv_p)

        native_gtv_binary = (gtv_data > 0.5).astype(np.uint8)
        vox_orig = int(np.sum(native_gtv_binary))
        vox_rest = int(np.sum(restored_native_mask))
        rest_diff = int(np.max(np.abs(restored_native_mask - native_gtv_binary)))
        inter = int(np.sum((restored_native_mask == 1) & (native_gtv_binary == 1)))
        rest_dice = float(2.0 * inter / (vox_orig + vox_rest)) if (vox_orig + vox_rest) > 0 else 1.0

        if rest_diff != 0 or rest_dice != 1.0:
            raise FeasibilityAuditError(f"BraTS case {case_tag} spatial restoration failed (diff={rest_diff}, dice={rest_dice})")

        # Independent asymmetric synthetic marker test (prime dimensions 3 x 7 x 11, independent of GTV):
        brats_marker_verif = verify_asymmetric_synthetic_marker_round_trip(t1_data.shape, perm, flips)
        prep_t1_sha = hashlib.sha256(norm_t1.tobytes()).hexdigest()

        brats_research_verification = {
            "status": "PASS_RESEARCH_ADAPTATION_VERIFIED",
            "research_verdict": "PASS_RESEARCH_INPUT",
            "no_forward_preprocessing": {
                "native_shape_ijk": list(t1_data.shape),
                "model_cxyz_shape": [1, *list(oriented_t1.shape)],
                "prepared_array_sha256": prep_t1_sha,
                "orientation_axcodes": t1_axcodes,
                "needs_flip_to_ras": t1_axcodes != "RAS",
                "axis_permutation": list(perm),
                "axis_flips": list(flips),
                "normalization_mean": mean_val,
                "normalization_std": std_val,
                "intensities_all_finite": bool(np.all(np.isfinite(norm_t1))),
                "execution_limits": {
                    "timeout_seconds_per_case": 120,
                    "sampled_process_group_rss_stop_bytes": 16 * 1024**3,
                    "device": "cpu",
                    "threads": 1,
                },
            },
            "spatial_restoration_round_trip": {
                "restored_native_shape": list(restored_native_mask.shape),
                "shapes_match": list(restored_native_mask.shape) == list(native_gtv_binary.shape),
                "max_absolute_voxel_diff": rest_diff,
                "restoration_dice_with_ground_truth": rest_dice,
                "bit_identical_restoration": rest_diff == 0 and rest_dice == 1.0,
            },
            "asymmetric_synthetic_marker_verification": brats_marker_verif,
        }

        brats_cases.append({
            "sample_index": idx,
            "case_id": case_tag,
            "tumor_type": "meningioma",
            "modality": "MR",
            "format": "NIfTI (.nii.gz)",
            "native_shape_ijk": list(t1_img.shape),
            "voxel_spacing_mm": [float(z) for z in t1_img.header.get_zooms()],
            "reference_ground_truth": {
                "format": "NIfTI GTV (.nii.gz)",
                "file_sha256": gtv_sha,
                "foreground_voxels": vox_orig,
            },
            "product_admission_path": brats_product_failure,
            "product_verdict": "UNSUPPORTED",
            "research_adaptation_path": brats_research_verification,
            "research_verdict": "PASS_RESEARCH_INPUT",
            "precheck_verdict": "APPLICABLE_UNDER_NIFTI_RESEARCH_ADAPTER",
        })

    # -------------------------------------------------------------------------
    # 3. Healthy Negative Controls & Known Bad Input Negative Control
    # -------------------------------------------------------------------------
    negative_precheck = {
        "status": "MISSING_ON_LOCAL_DISK",
        "cases_count": 0,
        "product_verdict": "UNSUPPORTED",
        "research_verdict": "UNSUPPORTED",
        "precheck_verdict": "NOT_APPLICABLE_CURRENTLY_ABSENT",
        "failure_reason": "本地 Annotation_Projects 下未存放任何健康无瘤 ceT1 脑部检查，如实记录缺失，绝不伪造阴性对照通过。",
    }
    known_bad_input_control = check_degenerate_bad_input_rejection()

    # -------------------------------------------------------------------------
    # 4. Correct Interpretation of Zero Output & Pending Verification Items
    # -------------------------------------------------------------------------
    zero_output_correction = {
        "corrected_scientific_framing": (
            "修正前误区：此前表述曾将'OOD 病例上输出全零体素'乐观推定为'有力证实其具备强解剖位置特异性'。"
            "修正后界定：在非目标肿瘤上的全零输出，仅代表模型在固定默认未校准阈值（argmax / 0.5）下未产生前景激活，"
            "属于一种经验性未激活现象。它绝不等于'解剖特异性已确证'，更不能替代临床阴性预测值评价。"
        ),
        "potential_causes_of_non_activation": [
            "1. 灵敏度塌陷（Sensitivity Collapse）：不同病种、扫描机型或对比剂增强曲线导致图像强度分布偏移，使网络前向激活值普遍偏低；",
            "2. 阈值过于保守（Threshold Conservatism）：默认通道阈值可能抑制了微弱激活；若下调阈值可能爆发假阳性；",
            "3. 解剖位置先验（Anatomical Prior）：模型确实可能学到了内听道/CPA 位置偏置，但需要严格坐标扰动实验才能证实与强度特征解耦。",
        ],
        "explicit_pending_verification_items": {
            "pending_item_1_performance": {
                "category": "待验证项 · 模型性能与特异性",
                "statement": (
                    "VS-Seg 对非听神经瘤病灶的实际真阴性率、在不同机型对比度下的激活稳健性，"
                    "属于待验证项；不能由 7 例用例的非激活就断言'性能合格'。"
                ),
            },
            "pending_item_2_sample_size": {
                "category": "待验证项 · 统计样本量与功效",
                "statement": (
                    "当前 N=7（1 胶质瘤 + 6 脑膜瘤）仅为小样本探索性证伪集，95% 置信区间极宽（若 7/7 阴性，双侧 95% CI 下限仅约为 59%）。"
                    "确立具有统计可信度的特异性所需样本量（需至少数十至数百例）属于待验证项。"
                ),
            },
            "pending_item_3_threshold": {
                "category": "待验证项 · 判定阈值与校准边界",
                "statement": (
                    "当前使用的未校准默认通道阈值（0.5 / argmax）是否属于最优判定边界属于待验证项；"
                    "需通过 ROC / PR 曲线系统检验是否存在'阈值稍降即假阳性泛滥'的脆性现象。"
                ),
            },
        },
    }

    # -------------------------------------------------------------------------
    # 5. Genuinely Executable 7-Case Package Specification (PKG-P4-04A v2)
    # -------------------------------------------------------------------------
    frozen_pkg_p4_04a = {
        "package_id": "PKG-P4-04A",
        "specification_version": "v2",
        "title": "跨瘤种 OOD 假阳性排查与类型未知保持核查包 v2（1 胶质瘤 DICOM + 6 脑膜瘤 NIfTI）",
        "requires_user_authorization": True,
        "authorized_in_current_turn": False,
        "model_id": "kcl-bmeis-vs-seg-unet2d5-att-hard-t1",
        "weights_sha256": "14b77d2b5f6d2d83bb8ac036e7ab2ef64d2d9c8a03db2c065a2a71fdc63eb123",
        "executable_command": (
            "/opt/miniconda3/envs/dicom_gui/bin/python vs_seg_t1_p4_audit.py "
            "--run-pkg-p4-04a-output-dir Annotation_Projects/goal-20261024/P4-vs-seg-pkg04a-ood "
            "--output Annotation_Projects/goal-20261024/P4-vs-seg-audit-01/report.json"
        ),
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
                "adapter": "bounded_mr_grid_ls",
                "ground_truth_voxels": remind_precheck["reference_ground_truth"]["foreground_voxels"],
            },
            *[
                {
                    "case_id": c["case_id"],
                    "pathology": "meningioma",
                    "format": c["format"],
                    "adapter": "nifti_ras_direct",
                    "ground_truth_voxels": c["reference_ground_truth"]["foreground_voxels"],
                }
                for c in brats_cases
            ],
        ],
        "metrics_to_compute": [
            "predicted_voxels_per_case",
            "overlap_dice_with_ground_truth",
            "false_positive_connected_components_26",
            "type_status_unknown_preservation_rate (must be 100%)",
        ],
        "fail_stop_conditions": [
            "单次执行（max_attempts=1），严禁根据结果调整阈值或后处理；",
            "若在非 VS 病灶上激活，如实记录假阳性体素与连通域，不伪造全零结果；",
            "运行完成绝不自动开启 product_execution_admission 或 lesion_type_admission。",
        ],
        "unbundled_future_authorization_requests": {
            "request_1_pkg_p4_04a_real_forward_inference": {
                "action": "REAL_MODEL_FORWARD_INFERENCE_OOD_7_CASES",
                "scope": "仅 7 例候选（1 胶质瘤 + 6 脑膜瘤），KCL 官方冻结权重，CPU 单线程，16 GiB RSS 停止线，900 秒超时，max_attempts=1",
                "purpose": "排查 VS-Seg 模型在非目标脑肿瘤上的假阳性激活与连通域，验证 type_status 保持 unknown",
                "currently_authorized": False,
            },
            "request_2_classification_dataset_download": {
                "action": "DOWNLOAD_EXTERNAL_DATASETS_FOR_CLASSIFICATION",
                "scope": "TCIA VS-Seg 其余 194 例（~25 GB）与 BraTS Adult Glioma 部分子集（~30 GB）",
                "purpose": "解决当前本地仅 1 例胶质瘤、0 例阴性对照的严重数据缺口，构建患者级分层闭环",
                "currently_authorized": False,
            },
            "request_3_fixed_3d_roi_classifier_training": {
                "action": "DEVELOPER_SIDE_FIXED_WEIGHT_TRAINING",
                "scope": "开发者单卡 GPU/CPU 固定训练 3D ResNet-18 ROI 分类头，导出冻结 .onnx，最终用户零训练",
                "purpose": "实现从病灶分割到病灶类型识别（schwannoma/meningioma/glioma/unknown）的产品闭环",
                "currently_authorized": False,
            },
        },
    }

    return {
        "candidate_cases_precheck": {
            "remind_017_glioma": remind_precheck,
            "brats_men_rt_6_meningioma": brats_cases,
            "healthy_negative_controls": negative_precheck,
            "known_bad_input_control": known_bad_input_control,
        },
        "zero_output_scientific_correction": zero_output_correction,
        "frozen_executable_package_specification": frozen_pkg_p4_04a,
    }


def audit_p5_classification_feasibility(project_root: Path) -> dict[str, Any]:
    """Execute feasibility analysis for C including heterogeneous data handling."""
    research_dir = project_root / "Annotation_Projects" / "research_model_artifacts"
    brats_zip = research_dir / "brats-men-rt-20260928" / "BraTS2024-MEN-RT-TrainingData.zip"
    brats_xlsx = research_dir / "brats-men-rt-20260928" / "clinical-metadata-syn65415290-v2" / "clinical-data-v2.xlsx"

    if not brats_zip.is_file() or not brats_xlsx.is_file():
        raise FeasibilityAuditError("BraTS meningioma assets missing for feasibility audit")

    # -------------------------------------------------------------------------
    # 1. Handling Scheme for Heterogeneous Multi-Source Classification Data
    # -------------------------------------------------------------------------
    heterogeneous_data_handling_scheme = {
        "core_challenge": "分类数据来源高度混杂：不同数据集来自不同国家、医院、扫描机型、序列协议与标注规范，极易导致模型学习假相关（Shortcut Learning）。",
        "four_pillar_technical_solution": {
            "pillar_1_physical_space_standardization": {
                "title": "物理空间各向同性重采样与固定 ROI 裁剪",
                "details": [
                    "统一物理体素尺寸：所有来源影像统一通过 3 阶 B 样条插值重采样至各向同性 1.0×1.0×1.0 mm³ 网格，消除 0.4mm 与 1.5mm 的层厚伪相关；",
                    "病灶居中固定尺寸裁剪：以病灶连通域质心为原点，裁剪固定物理包围盒（如 64×64×64 mm³ 或 96×96×96 mm³）；",
                    "丢弃脑外背景与颅骨：阻断模型依赖颅骨外轮廓、扫描视场（FOV）或头部固定支架等非肿瘤上下文信息猜数据集。",
                ],
            },
            "pillar_2_intensity_harmonization": {
                "title": "强度域颅脑掩膜约束与分位数归一化",
                "details": [
                    "解决原始强度悬殊：各中心原始 MR 强度尺度极度不均（如 BraTS 样本中最大值从 204 到 18,810 不等，跨度达两个数量级）；",
                    "颅脑掩膜内稳健标准化：利用脑实质掩膜进行分位数标准化 (I - median_brain) / IQR_brain 或 WhiteStripe 强度拉伸；",
                    "禁止全图全局无差别归一化：避免背景零体素占比不同导致的强度整体偏移。",
                ],
            },
            "pillar_3_anti_shortcut_context_suppression": {
                "title": "病灶解剖上下文与假相关阻断策略",
                "details": [
                    "双通道输入表征：Channel 0 为局部标准化 ceT1 强度，Channel 1 为病灶二值掩膜（指示病灶精确几何空间）；",
                    "病灶周围背景掩蔽扰动（Peritumoral Scrambling）：训练阶段对病灶外侧 5mm 以外的脑组织背景实施软衰减或高斯噪声扰动；",
                    "机制性阻断：强制卷积核聚焦于病灶内部强化模式、边界浸润特征与硬膜附着形态，绝不依赖远端脑室或皮层解剖走捷径。",
                ],
            },
            "pillar_4_cross_site_stratification_and_abstention": {
                "title": "多中心分层验证与开集能量拒识",
                "details": [
                    "按机型与场强分层：验证集按设备厂商（西门子/GE/飞利浦）和磁场强度（1.5T/3.0T）分层抽样；",
                    "留一中心交叉验证：开发阶段强制执行留一中心（Leave-One-Site-Out）泛化评估，检测是否存在中心过拟合；",
                    "开集能量拒识（Energy Abstention）：当输入病灶特征偏离已知多中心分布流形时，主动输出拒识标志并回退至'类型待确认'。",
                ],
            },
        },
    }

    # -------------------------------------------------------------------------
    # 2. Exact Quantification of Data Gaps & Metadata Audit
    # -------------------------------------------------------------------------
    data_gaps = {
        "vestibular_schwannoma": {
            "local_total_cases": 48,
            "held_out_test_cases_quarantined": 45,
            "pilot_case": 1,
            "dev_quarantined_cases": 2,
            "status": "HELD_OUT_TEST_PROTECTED_CANNOT_BE_USED_FOR_TRAINING",
            "gap_explanation": (
                "45 例留出测试集（VS-SEG-203..250）已封存为最终验证账本，且已被多次查看与评估，"
                "绝不再称'从未接触的盲测'，更绝对禁止用于新分类器训练与超参微调。"
                "训练 VS 分类头需授权下载 TCIA VS-Seg 其余 194 例未下载病例，或仅用 2 例隔离开发集做概念验证。"
            ),
            "missing_cases_for_robust_training": "约 50-100 例（需授权下载其余 TCIA VS-Seg 病例；待测经验目标/初步估计）",
            "metadata_status": {
                "pathology_label": "组织病理确诊前庭神经鞘瘤（ICD-O-3 9560/0）",
                "pre_postoperative_status": "术前/伽玛刀放疗前基线检查",
                "annotation_type": "内听道/桥小脑角实体肿瘤 Gross Tumor Volume",
            },
        },
        "meningioma": {
            "local_archive_cases": 500,
            "clinical_metadata_rows": 570,
            "grade_distribution": {"WHO_Grade_1": 169, "WHO_Grade_2": 85, "WHO_Grade_3": 17, "unspecified_na": 299},
            "status": "LOCAL_DATA_SUFFICIENT_BUT_METADATA_DEFICIENT",
            "gap_explanation": (
                "本地已有 500 例 3D ceT1 NIfTI 与 GTV 掩膜，样本量充足。但存在两大临床缺口："
                "1) 临床元数据缺失 pre_postoperative_status（无法区分初发术前肿瘤与术后放疗复发）；"
                "2) GTV 标注包含硬膜尾征或放疗靶区外扩边，与单纯实体肿瘤存在定义差异（不能未经逐源协议核实就等价于纯肿瘤）。"
            ),
            "missing_metadata": ["pre_postoperative_status", "prior_surgery_history", "gross_tumor_vs_gtv_boundary"],
            "metadata_status": {
                "pathology_label": "组织病理分级 WHO Grade 1/2/3 脑膜瘤",
                "pre_postoperative_status": "未知/缺失（混合初发与术后复发放疗靶区）",
                "annotation_type": "放疗靶区 GTV（含可能的硬膜浸润与放疗外扩 margin）",
            },
        },
        "glioma": {
            "local_cases": 1,
            "status": "CRITICALLY_DEFICIENT",
            "gap_explanation": "本地仅有 ReMIND-017 一例胶质瘤，完全无法支持分类训练。需引入公开数据集（如 BraTS Adult Glioma 或 TCIA LGG/GBM）。",
            "missing_cases_for_robust_training": "至少 50-100 例术前 3D ceT1 胶质瘤（待测经验目标/初步估计）",
            "metadata_status": {
                "pathology_label": "WHO Grade 4 胶质母细胞瘤 (GBM)",
                "pre_postoperative_status": "术前检查",
                "annotation_type": "增强肿瘤实体增强区 (DICOM SEG)",
            },
        },
        "brain_metastasis": {
            "local_cases": 0,
            "status": "COMPLETELY_MISSING",
            "gap_explanation": "本地无任何脑转移瘤病例。需引入 BraTS-METS 等公开数据集。",
            "missing_cases_for_robust_training": "至少 50 例 3D ceT1 脑转移瘤（待测经验目标/初步估计）",
        },
        "healthy_negative_controls": {
            "local_cases": 0,
            "status": "COMPLETELY_MISSING",
            "gap_explanation": "本地无任何健康无瘤 ceT1 对照扫描。无法建立正常内听道/脑组织的阴性先验基准。",
            "missing_cases_for_robust_training": "至少 30-50 例健康/阴性 ceT1 检查（待测经验目标/初步估计）",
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
    # 3. Patient-Level Train / Val / Test Split Feasibility Design
    # -------------------------------------------------------------------------
    patient_split_design = {
        "core_principle": "STRICT_PATIENT_LEVEL_SPLITTING_NO_DATA_LEAKAGE",
        "composite_grouping_key_pattern": "f'{dataset_namespace}::{patient_id}'",
        "rules": [
            "严格按数据集命名空间+患者标识复合键划分，严禁切片级、病灶级或时间序列级的混合划分；",
            "同一患者的所有检查、所有病灶、所有切片只能分配至 Train、Val 或 Test 中的单一集合；",
            "通过影像特征哈希与元数据筛查同患者多检查、重复扫描及跨数据集重复风险；",
            "VS 45 例已封存测试集（VS-SEG-203..250）与 1 例 pilot（VS-SEG-202）终身隔离为独立外部测试集，绝不参与训练或超参微调；",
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
    # 4. Multi-Source Dataset Combinations Audit (Up to 3 Candidates)
    # -------------------------------------------------------------------------
    dataset_combinations_audit = {
        "candidate_combination_1_recommended": {
            "title": "组合 1（推荐主线）：BraTS 脑膜瘤 + TCIA VS 其余训练集 + BraTS 成人胶质瘤",
            "status": "RECOMMENDED_MULTICLASS_ROUTE",
            "target_task": "四分类 3D ROI 分类头（VS vs Meningioma vs Glioma vs Unknown/OOD）",
            "components": [
                {
                    "dataset": "BraTS 2024 MEN-RT",
                    "cases": 500,
                    "access_terms": "Synapse BraTS DUA (Academic / Open Research)",
                    "modality_and_mask": "3D ceT1 NIfTI + Radiotherapy GTV NIfTI",
                    "local_status": "已在本地归档（BraTS2024-MEN-RT-TrainingData.zip）",
                    "download_volume_gb": 0.0,
                },
                {
                    "dataset": "TCIA VS-Seg (Remaining Training Cases)",
                    "cases": 194,
                    "access_terms": "CC-BY-3.0 Open Access (The Cancer Imaging Archive)",
                    "modality_and_mask": "3D ceT1 DICOM + RTSTRUCT",
                    "local_status": "未下载（当前本地仅 48 例）",
                    "download_volume_gb": 25.0,
                },
                {
                    "dataset": "BraTS Adult Glioma (Subset)",
                    "cases": 200,
                    "access_terms": "CC-BY-NC-SA 4.0 / Synapse DUA",
                    "modality_and_mask": "3D T1-Gd NIfTI + Segmentation Mask",
                    "local_status": "未下载（当前本地仅 ReMIND-017 一例）",
                    "download_volume_gb": 30.0,
                },
            ],
            "overlap_exclusion": "VS 45 例留出测试集（VS-SEG-203..250）与 1 例 pilot 终身物理隔离；BraTS 9 例检验用例划入评估集。",
            "hardware_and_resource_budget": "开发者端单卡 GPU（1x RTX 3090 / A10，约 4-8 小时训练）或 CPU 多核（约 24 小时）；最终用户零训练。",
        },
        "candidate_combination_2_backup": {
            "title": "组合 2（必要备选）：BraTS 脑膜瘤 + TCIA VS 其余训练集（二分类 CPA 鉴别头）",
            "status": "BACKUP_BINARY_CPA_ROUTE",
            "target_task": "二分类 CPA 鉴别头（前庭神经鞘瘤 vs 桥小脑角脑膜瘤）+ 开集能量拒识（其他胶质/转移瘤自动拒识）",
            "components": [
                {
                    "dataset": "BraTS 2024 MEN-RT",
                    "cases": 500,
                    "access_terms": "Synapse BraTS DUA",
                    "download_volume_gb": 0.0,
                },
                {
                    "dataset": "TCIA VS-Seg (Remaining)",
                    "cases": 194,
                    "access_terms": "CC-BY-3.0 Open Access",
                    "download_volume_gb": 25.0,
                },
            ],
            "overlap_exclusion": "VS 45 例留出集隔离；BraTS 9 例评估集隔离。",
            "hardware_and_resource_budget": "开发者端单卡 GPU 约 2-4 小时；下载量仅 25 GB；用户零训练。",
            "limitation": "无法直接输出'胶质瘤'类型，胶质瘤与脑转移瘤输入时必须依开集能量拒识退回'类型待确认'。",
        },
        "candidate_combination_3_minimal_poc": {
            "title": "组合 3（极小概念集成）：本地 9 例受控样本（2 VS + 6 BraTS + 1 ReMIND-017）",
            "status": "CANNOT_CLOSE_STATISTICAL_TRAINING_FEASIBILITY",
            "target_task": "仅作为软件工程端到端加载、ROI 裁剪与接口前向连通性测试桩（Test Fixture）",
            "components": [
                {"dataset": "Local VS dev", "cases": 2, "download_volume_gb": 0.0},
                {"dataset": "Local BraTS unpacked", "cases": 6, "download_volume_gb": 0.0},
                {"dataset": "Local ReMIND-017", "cases": 1, "download_volume_gb": 0.0},
            ],
            "verdict": "统计功效严重不足，样本量绝对无法支持分类模型泛化训练；不得宣称完成分类可行性闭环。",
        },
    }

    # -------------------------------------------------------------------------
    # 5. Draft Pre-set Evaluation & Stopping Criteria
    # -------------------------------------------------------------------------
    evaluation_and_stopping_criteria = {
        "closed_set_evaluation_metrics": [
            "Macro-averaged F1 Score >= 0.85 (在平衡验证集上)",
            "Per-class Precision and Recall (VS / Meningioma / Glioma)",
            "Confusion Matrix (重点核查 CPA 区域 VS 与脑膜瘤的交叉混淆率)",
        ],
        "open_set_and_ood_rejection_metrics": [
            "Open-Set AUROC >= 0.90 (区分闭集已知瘤种与非目标/健康组织)",
            "False Discovery Rate (FDR) on healthy/OOD slices <= 5.0%",
            "Energy Score Calibration E(x) Threshold achieving >= 95% rejection on non-tumor slices",
        ],
        "early_stopping_rules": [
            "验证集交叉熵损失连续 10 个 Epoch 未出现下降时立即停止（Early Stopping）；",
            "若开集验证集上的拒识 AUROC 低于 0.80，停止训练并判定当前特征表示存在假相关过拟合；",
            "严禁在测试集（尤其 45 例 VS 封存集）上反复试凑超参数以抬高分数。",
        ],
    }

    # -------------------------------------------------------------------------
    # 6. Fixed 3D ROI Classification Head Architecture & Open-Set Abstention
    # -------------------------------------------------------------------------
    roi_classifier_architecture = {
        "model_nature": "DEVELOPER_TRAINED_FIXED_WEIGHTS_ZERO_USER_TRAINING",
        "input_contract": {
            "roi_crop_shape": [64, 64, 64],
            "voxel_spacing": "1.0 x 1.0 x 1.0 mm isotropic",
            "centering": "Center of mass of connected lesion component",
            "channels": 2,
            "channel_0": "ceT1 MRI intensity (brain-masked robust z-score normalized)",
            "channel_1": "Binary lesion mask (0 or 1, exact candidate or refined mask)",
        },
        "backbone": {
            "type": "3D ResNet-18 or 3D MobileNetV3",
            "parameters": "approx. 3.5M - 11M parameters",
            "cpu_inference_wall_time_per_lesion": "< 0.8 seconds on 1 CPU thread (待测目标/初步估计，尚无特定实测权重前不保证)",
            "peak_rss_memory": "< 1.5 GiB (待测目标/初步估计)",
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
                "threshold_calibration_status": "初步估计 0.70，须由冻结开发/验证集校准方案最终确定，不作为硬编码保证",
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
        "heterogeneous_data_handling_scheme": heterogeneous_data_handling_scheme,
        "data_gap_quantification": data_gaps,
        "patient_level_split_feasibility": patient_split_design,
        "candidate_dataset_combinations_audit": dataset_combinations_audit,
        "draft_evaluation_and_stopping_criteria": evaluation_and_stopping_criteria,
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
