#!/usr/bin/env python3
"""P4 VS-Seg T1 可执行准入核查与默认候选载入全链路验收测试（不运行真实模型前向推理）。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import numpy as np
from PySide6.QtCore import QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QPushButton

from annotation_lab import MeshView
from constants import TOOL_SEG_BRUSH, TOOL_SEG_ERASE
from main import MedicalViewer
from p5_lesion_type_audit import (
    P5_READONLY_AUDIT_SCHEMA,
    audit_p5_lesion_type_readonly,
)
from p5_ood_and_feasibility import (
    SCHEMA_VERSION as OOD_FEASIBILITY_SCHEMA,
)
from p5_ood_and_feasibility import (
    audit_p4_ood_input_contracts,
    audit_p5_classification_feasibility,
)
from study_data import read_series_directory
from tumor_model_admission import (
    VS_SEG_CARD,
    CandidateAdmissionError,
    build_confirmed_vs_t1_request,
    default_vs_t1_candidate_identity_provider,
    lookup_confirmed_vs_t1_sequence_evidence,
    qualify_bound_candidate_mask,
)
from vs_seg_t1_adapter import prepare_vs_t1_image
from vs_seg_t1_p4_audit import (
    AUDIT_SCHEMA,
    LEDGER_45_SCHEMA,
    PKG_P4_00_REL_DIR,
    PKG_P4_01_REL_DIR,
    PKG_P4_01_SCHEMA,
    SEALED_203_CANDIDATE_MASK_NPY_SHA256,
    SEALED_240_INPUT_SHA256,
    SEALED_240_REFERENCE_MASK_SHA256,
    SEALED_240_SOURCE_BINDING_SHA256,
    P4AuditError,
    audit_vs_seg_p4_admission,
    load_nifti_zyx_uint8,
    run_pkg_p4_00_vs_seg_203,
    run_pkg_p4_01_vs_seg_240,
    verify_pkg_p4_00_artifact,
)
from vs_seg_t1_research_adapter import (
    ResearchInputRejected,
    prepare_research_nifti_input,
    verify_synthetic_marker_round_trip,
)
from vs_seg_t1_supervisor import VSWorkerSupervisor
from vs_seg_t1_worker import (
    attested_candidate_record,
    load_bound_candidate_npz,
    load_staged_worker_input,
    save_bound_candidate_npz,
    stage_vs_t1_worker_job,
    verify_worker_candidate,
    write_worker_candidate,
)

_CHECKS: list[bool] = []


def check(cond: bool, label: str) -> None:
    _CHECKS.append(bool(cond))
    print(('  PASS ' if cond else '  FAIL ') + label)
    if not cond:
        raise AssertionError(label)


def test_p4_executable_audit_and_tamper_controls() -> dict:
    print('\n[1. P4 VS-Seg T1 可执行准入核查与篡改反例验证]')
    report = audit_vs_seg_p4_admission(_ROOT, verify_sample_dicom_inputs=True)
    check(
        report['schema'] == AUDIT_SCHEMA
        and report['status'] == 'PASS_CANDIDATE_REVIEW_ADMITTED_PRODUCT_EXECUTION_GATED',
        'audit_vs_seg_p4_admission 完成全量核查并返回 PASS_CANDIDATE_REVIEW_ADMITTED_PRODUCT_EXECUTION_GATED',
    )

    ic = report['supported_input_contract']
    check(
        ic['supported_modality'] == 'MR'
        and ic['required_sequences'] == ['confirmed contrast-enhanced T1-weighted MRI']
        and ic['dicom_text_auto_confirm_rejected'] is True
        and ic['local_verified_inventory']['training_overlap_quarantine_cases'] == ['VS-SEG-002', 'VS-SEG-003']
        and ic['local_verified_inventory']['held_out_author_test_cases_total'] == 46
        and ic['local_verified_inventory']['held_out_batch_target_cases_count'] == 45,
        '输入合同明确限定 MR + 已确认 ceT1 清单证据，隔离 2 例训练集重叠病例与 46 例留出测试病例',
    )

    ar = report['model_assets_and_spatial_roundtrip']
    check(
        ar['kcl_source_and_weights_verified'] is True
        and ar['state_dict_entries'] == 256
        and ar['state_dict_numel'] == 3455790
        and ar['monai_adapter_bit_exact'] is True
        and ar['worker_contract_probe_passed'] is True
        and ar['rtstruct_axis_correction']['verified_cases'] == 46
        and len(ar['live_dicom_and_roundtrip_checks']) == 4
        and all(item['spatial_roundtrip_exact'] is True for item in ar['live_dicom_and_roundtrip_checks'])
        and all(
            item['matches_sealed_run_json'] is True
            for item in ar['live_dicom_and_roundtrip_checks']
            if item['case'] in ('VS-SEG-203', 'VS-SEG-241')
        ),
        '固定 KCL 源码/权重、MONAI 0.4 五方向逐位一致、46 例 RTSTRUCT 轴修正与实时 DICOM 预处理摘要复核全部通过',
    )

    se = report['sealed_evaluation_evidence']
    check(
        se['batch_20260924_files_verified'] == 70
        and se['batch_20260925_files_verified'] == 25
        and se['completed_valid_cases'] == 44
        and se['held_out_target_cases'] == 45
        and se['combined_44_case_metrics']['source_grid_restore_verified_count'] == 44
        and se['combined_44_case_metrics']['missed_reference_components_total'] == 0
        and abs(se['combined_44_case_metrics']['dice']['mean'] - 0.9392470291839659) < 1e-12
        and abs(se['combined_44_case_metrics']['dice']['median'] - 0.9446003703405351) < 1e-12
        and abs(se['combined_44_case_metrics']['hd95_mm']['median'] - 0.8203125) < 1e-12,
        '封存 95 份评测回执 SHA-256 全部匹配，44/45 留出病例源网格恢复 44/44、0 漏检连通域、Dice 中位数 0.9446、HD95 中位数 0.8203 mm',
    )

    ex240 = se['excluded_case_240']
    check(
        ex240['case'] == 'VS-SEG-240'
        and ex240['status'] == 'resource_monitor_failed'
        and ex240['failure_code'] == 'rss_monitor_failed'
        and ex240['metrics_status'] == 'not_computed'
        and ex240['reference_read'] is False
        and ex240['is_zero_dice_segmentation_failure'] is False,
        'VS-SEG-240 明确记录为 rss_monitor_failed（无有效输出、未读真值），绝不计作零分分割失败',
    )

    gates = report['admission_gates_and_gaps']
    on_disk = se['on_disk_candidate_mask_artifacts']
    pkg00_ver = on_disk.get('pkg_p4_00_artifact_verification', {})
    check(
        gates['VS_SEG_CARD']['candidate_mask_admission']['admitted'] is True
        and gates['VS_SEG_CARD']['engineering_readiness_admission']['admitted'] is False
        and gates['VS_SEG_CARD']['execution_request_admission']['admitted'] is False
        and gates['VS_SEG_CARD']['product_execution_admission']['admitted'] is False
        and gates['VS_SEG_CARD']['lesion_type_admission']['admitted'] is False
        and gates['BIOMEDPARSE_CARD']['candidate_mask_admission']['admitted'] is False
        and gates['completing_45_of_45_ledger_auto_closes_gates'] is False
        and all(
            g.get('auto_closed_by_45_of_45_ledger') is False
            for g in gates['remaining_gaps_for_vs_seg_t1']
            if g['gate'] in ('cpu_budget', 'patient_validation')
        )
        and all(
            pkg.get('auto_closes_admission_gates') is False
            for pkg in report['bounded_verification_packages']
            if pkg['package_id'] in ('PKG-P4-01', 'PKG-P4-02')
        )
        and on_disk['persisted_historical_model_prediction_arrays_count'] == 0
        and on_disk['has_loadable_historical_model_candidate_mask'] is False
        and on_disk['persisted_model_candidate_npz_count'] == 2
        and on_disk['has_loadable_real_model_candidate_mask'] is True
        and on_disk['pkg_p4_00_status'] == 'verified_and_loadable'
        and on_disk['pkg_p4_01_status'] == 'verified_and_loadable'
        and on_disk['ui_candidate_entry_status'] == 'ready_with_verified_pkg_p4_00_real_model_candidate_artifact'
        and on_disk['candidate_origin_semantics'] == 'self_declared_origin_tag_not_proof_of_model_execution'
        and on_disk['digest_mismatch_policy'] == 'preserve_difference_and_stop_pass_judgment_never_modify_output'
        and pkg00_ver.get('case') == 'VS-SEG-203'
        and pkg00_ver.get('matches_sealed_20260924_candidate_mask_sha256') is True
        and pkg00_ver.get('restored_candidate_mask_npy_sha256') == SEALED_203_CANDIDATE_MASK_NPY_SHA256
        and pkg00_ver.get('candidate_voxels') == 8449
        and se.get('completed_valid_cases_including_pkg_p4_01') == 45
        and len(report['bounded_verification_packages']) == 6
        and report['bounded_verification_packages'][0]['package_id'] == 'PKG-P4-00',
        'VS_SEG_CARD 保持执行/产品/瘤种门关闭，明确 45/45 账本不自动关闭准入门，并核验 PKG-P4-00 与 PKG-P4-01 真实模型候选产物落盘',
    )

    # 负向反例 0a：PKG-P4-00 与 PKG-P4-01 严格限制单次执行（max_attempts=1），若目标目录已存在则立即拒绝重试
    pkg00_existing_dir = _ROOT / 'Annotation_Projects' / PKG_P4_00_REL_DIR
    try:
        run_pkg_p4_00_vs_seg_203(pkg00_existing_dir, project_root=_ROOT)
        retried_pkg00 = True
    except P4AuditError as exc:
        retried_pkg00 = 'max_attempts=1' not in str(exc)
    check(not retried_pkg00, '负向反例：PKG-P4-00 严格单次执行（max_attempts=1），目标目录已存在时拒绝重复运行')

    pkg01_existing_dir = _ROOT / 'Annotation_Projects' / PKG_P4_01_REL_DIR
    try:
        run_pkg_p4_01_vs_seg_240(pkg01_existing_dir, project_root=_ROOT)
        retried_pkg01 = True
    except P4AuditError as exc:
        retried_pkg01 = 'max_attempts=1' not in str(exc)
    check(not retried_pkg01, '负向反例：PKG-P4-01 严格单次执行（max_attempts=1），目标目录已存在时拒绝重复运行')

    # 负向反例 0b（收紧口径 #1）：当新旧 mask 摘要不一致时，必须原样保留差异产物并停止通过判定，绝不修改输出去匹配旧摘要
    with tempfile.TemporaryDirectory() as tmp:
        mismatch_root = Path(tmp)
        mismatch_out = mismatch_root / 'pkg00_mismatch_out'
        fake_worker = mismatch_root / 'fake_mismatch_worker.py'
        fake_worker.write_text(
            f'import sys\n'
            f'from pathlib import Path\n'
            f'import numpy as np\n'
            f'sys.path.insert(0, {repr(str(_ROOT))})\n'
            f'from vs_seg_t1_worker import load_staged_worker_input, write_worker_candidate\n'
            f'job_dir = Path(sys.argv[sys.argv.index("--job-dir") + 1])\n'
            f'request, image = load_staged_worker_input(job_dir)\n'
            f'mask_xyz = np.zeros(tuple(int(v) for v in image.shape[1:]), dtype=np.uint8)\n'
            f'mask_xyz[10:15, 10:15, 5:8] = 1\n'
            f'write_worker_candidate(job_dir, request, mask_xyz)\n',
            encoding='utf-8',
        )
        orig_sup_init = VSWorkerSupervisor.__init__

        def _patched_sup_init(self, *, python_executable, kcl_source, weights_path, max_rss_bytes, **kwargs):
            kwargs['worker_script'] = fake_worker
            orig_sup_init(
                self,
                python_executable=sys.executable,
                kcl_source=kcl_source,
                weights_path=weights_path,
                max_rss_bytes=max_rss_bytes,
                **kwargs,
            )

        with patch.object(VSWorkerSupervisor, '__init__', _patched_sup_init):
            try:
                run_pkg_p4_00_vs_seg_203(mismatch_out, project_root=_ROOT, python_executable=sys.executable)
                mismatch_stopped = False
            except P4AuditError as exc:
                mismatch_stopped = 'candidate_mask_sha256 mismatch' in str(exc)

        preserved_npy = mismatch_out / 'restored-candidate-mask-zyx.npy'
        preserved_run = json.loads((mismatch_out / 'run.json').read_text(encoding='utf-8'))
        preserved_arr = np.load(preserved_npy, allow_pickle=False)
        fake_ann = mismatch_root / 'Annotation_Projects'
        (fake_ann / 'vs-seg-t1-45-batch-20260924-evidence' / 'cases' / 'case_203').mkdir(parents=True)
        for fname in ('run.json', 'metrics.json'):
            shutil.copy2(
                _ROOT / 'Annotation_Projects' / 'vs-seg-t1-45-batch-20260924-evidence' / 'cases' / 'case_203' / fname,
                fake_ann / 'vs-seg-t1-45-batch-20260924-evidence' / 'cases' / 'case_203' / fname,
            )
        shutil.copytree(mismatch_out, fake_ann / PKG_P4_00_REL_DIR)
        try:
            verify_pkg_p4_00_artifact(fake_ann, verify_live_dicom_load=False)
            verify_rejected_mismatch = False
        except P4AuditError as exc:
            verify_rejected_mismatch = 'candidate_mask_sha256 mismatch' in str(exc)

        check(
            mismatch_stopped
            and verify_rejected_mismatch
            and preserved_npy.is_file()
            and int(np.count_nonzero(preserved_arr)) == 75
            and preserved_run['status'] == 'stopped_digest_mismatch'
            and preserved_run['failure_code'] == 'candidate_mask_sha256_mismatch'
            and preserved_run['digest_mismatch_action'] == 'preserved_difference_and_stopped_pass_judgment'
            and preserved_run['matches_sealed_20260924_candidate_mask_sha256'] is False
            and preserved_run['actual_candidate_mask_npy_sha256'] != SEALED_203_CANDIDATE_MASK_NPY_SHA256
            and preserved_run['reference_read_after_verified_success'] is False
            and not (mismatch_out / 'VS-SEG-203_bound_candidate.npz').exists(),
            '收紧口径 #1：新旧 mask 摘要不一致时保留差异 .npy 与 stopped_digest_mismatch 回执、不生成通过 .npz 并立即停止通过判定',
        )

    # 负向反例 1：篡改 manifest 的 author_split_sha256 时，lookup_confirmed_vs_t1_sequence_evidence 拒绝返回证据
    s202 = read_series_directory(
        str(_ROOT / 'Annotation_Projects' / 'vs-seg-test-20260923' / 'rtutils-dicom' / 'case_202' / 't1')
    ).series[0]
    with tempfile.TemporaryDirectory() as tmp:
        fake_root = Path(tmp)
        (fake_root / 'vs-seg-test-20260923').mkdir(parents=True)
        orig_manifest = json.loads(
            (_ROOT / 'Annotation_Projects' / 'vs-seg-test-20260923' / 'manifest.json').read_text(encoding='utf-8')
        )
        orig_pairing = json.loads(
            (_ROOT / 'Annotation_Projects' / 'vs-seg-test-20260923' / 'pairing.json').read_text(encoding='utf-8')
        )
        tampered_manifest = {**orig_manifest, 'author_split_sha256': '0' * 64}
        (fake_root / 'vs-seg-test-20260923' / 'manifest.json').write_text(
            json.dumps(tampered_manifest), encoding='utf-8'
        )
        (fake_root / 'vs-seg-test-20260923' / 'pairing.json').write_text(
            json.dumps(orig_pairing), encoding='utf-8'
        )
        check(
            lookup_confirmed_vs_t1_sequence_evidence(s202, manifest_root=fake_root) is None
            and default_vs_t1_candidate_identity_provider(s202, manifest_root=fake_root) is None,
            '负向反例：来源清单 author_split_sha256 被篡改时，序列证据查找与默认 provider 立即拒绝（返回 None）',
        )

        # 负向反例 1b：保持 author_split_sha256 不变但篡改 manifest 内容（如注入伪造条目），SHA-256 固定门立即拒绝
        forged_manifest = {
            **orig_manifest,
            'downloads': [*orig_manifest['downloads'], {'forged': True}],
        }
        (fake_root / 'vs-seg-test-20260923' / 'manifest.json').write_text(
            json.dumps(forged_manifest), encoding='utf-8'
        )
        check(
            lookup_confirmed_vs_t1_sequence_evidence(s202, manifest_root=fake_root) is None,
            '负向反例：保持 author_split_sha256 不变但篡改 manifest 内容时，文件级 SHA-256 固定门立即拒绝',
        )

    # 负向反例 1c：训练集重叠病例 VS-SEG-002 默认被 default_vs_t1_candidate_identity_provider 拒绝（返回 None）
    s002 = read_series_directory(
        str(_ROOT / 'Annotation_Projects' / 'recovered_vestibular_schwannoma_cases' / 'dicom' / 'VS-SEG-002' / 't1')
    ).series[0]
    check(
        default_vs_t1_candidate_identity_provider(s002) is None
        and lookup_confirmed_vs_t1_sequence_evidence(s002) is None
        and default_vs_t1_candidate_identity_provider(
            s002, allow_quarantined_training_overlap=True
        ) is not None,
        '负向反例：训练集重叠病例 VS-SEG-002 默认被产品 provider 隔离拒绝（返回 None）',
    )

    # 负向反例 2：篡改封存评测目录中任一 run.json 或伪造 VS-SEG-240 metrics.json 时，P4 核查抛 P4AuditError
    with tempfile.TemporaryDirectory() as tmp:
        tmp_proj = Path(tmp)
        ann = tmp_proj / 'Annotation_Projects'
        shutil.copytree(
            _ROOT / 'Annotation_Projects' / 'recovered_vestibular_schwannoma_cases',
            ann / 'recovered_vestibular_schwannoma_cases',
            ignore=shutil.ignore_patterns('dicom', '*.zip'),
        )
        (ann / 'vs-seg-test-20260923').mkdir(parents=True)
        for fname in ('manifest.json', 'pairing.json', 'axis-corrected-vtk-crosscheck.json'):
            shutil.copy2(
                _ROOT / 'Annotation_Projects' / 'vs-seg-test-20260923' / fname,
                ann / 'vs-seg-test-20260923' / fname,
            )
        (ann / 'vs-seg-t1-20260923').mkdir(parents=True)
        os.symlink(
            _ROOT / 'Annotation_Projects' / 'vs-seg-t1-20260923' / 'UNet2d5_Att_Hard_T1_final.zip',
            ann / 'vs-seg-t1-20260923' / 'UNet2d5_Att_Hard_T1_final.zip',
        )
        # verify_kcl_assets refuses symlinks for weights_path, so copy the 34MB zip or test ledger tamper directly
        os.unlink(ann / 'vs-seg-t1-20260923' / 'UNet2d5_Att_Hard_T1_final.zip')
        shutil.copy2(
            _ROOT / 'Annotation_Projects' / 'vs-seg-t1-20260923' / 'UNet2d5_Att_Hard_T1_final.zip',
            ann / 'vs-seg-t1-20260923' / 'UNet2d5_Att_Hard_T1_final.zip',
        )
        probe_dst = ann / 'vs-seg-t1-20260923' / 'cpu-strict-load-20260923'
        probe_dst.mkdir(parents=True)
        shutil.copytree(
            _ROOT / 'Annotation_Projects' / 'vs-seg-t1-20260923' / 'cpu-strict-load-20260923' / 'kcl_source',
            probe_dst / 'kcl_source',
        )
        for fname in (
            'strict-load-result.json',
            'product-adapter-monai-crosscheck.json',
            'worker-contract-probe-result.json',
        ):
            shutil.copy2(
                _ROOT / 'Annotation_Projects' / 'vs-seg-t1-20260923' / 'cpu-strict-load-20260923' / fname,
                probe_dst / fname,
            )
        shutil.copytree(
            _ROOT / 'Annotation_Projects' / 'vs-seg-t1-45-batch-20260924-evidence',
            ann / 'vs-seg-t1-45-batch-20260924-evidence',
        )
        shutil.copytree(
            _ROOT / 'Annotation_Projects' / 'vs-seg-t1-10-batch-20260925-evidence',
            ann / 'vs-seg-t1-10-batch-20260925-evidence',
        )
        # 先验证未篡改副本通过（skip live dicom）
        clean_copy_report = audit_vs_seg_p4_admission(tmp_proj, verify_sample_dicom_inputs=False)
        check(clean_copy_report['status'] == 'PASS_CANDIDATE_REVIEW_ADMITTED_PRODUCT_EXECUTION_GATED', '未篡改证据副本核查通过')

        # 在 case_240 下伪造一份零分 metrics.json（即使不改 run.json）
        fake_m240 = ann / 'vs-seg-t1-45-batch-20260924-evidence' / 'cases' / 'case_240' / 'metrics.json'
        fake_m240.write_text('{"dice": 0.0}\n', encoding='utf-8')
        try:
            audit_vs_seg_p4_admission(tmp_proj, verify_sample_dicom_inputs=False)
            caught_240 = False
        except P4AuditError:
            caught_240 = True
        fake_m240.unlink()
        check(caught_240, '负向反例：若把 VS-SEG-240 伪造出 metrics.json（零分分割结果），P4 核查立即报错拒绝')

        # 篡改 case_203/run.json 的字节
        r203 = ann / 'vs-seg-t1-45-batch-20260924-evidence' / 'cases' / 'case_203' / 'run.json'
        r203.write_text(r203.read_text(encoding='utf-8') + '\n', encoding='utf-8')
        try:
            audit_vs_seg_p4_admission(tmp_proj, verify_sample_dicom_inputs=False)
            caught_digest = False
        except P4AuditError:
            caught_digest = True
        check(caught_digest, '负向反例：封存回执字节被篡改时，manifest SHA-256 校验立即报错拒绝')

    return report


def test_default_provider_real_vs_seg_202_ui_closed_loop() -> None:
    print('\n[2. 留出测试病例 VS-SEG-202 默认界面入口候选载入 → 复核 → 采用 → 精修 → 3D → 保存重开闭环]')
    QApplication.instance() or QApplication(sys.argv[:1])
    dicom_202 = _ROOT / 'Annotation_Projects' / 'vs-seg-test-20260923' / 'rtutils-dicom' / 'case_202' / 't1'
    ref_202 = (
        _ROOT / 'Annotation_Projects' / 'vs-seg-test-20260923'
        / 'rtutils-reference-masks-axis-corrected' / 'case_202'
        / 'VS-SEG-202_T1_reference_rtutils_axis_corrected.nii.gz'
    )
    series_202 = read_series_directory(str(dicom_202)).series[0]
    ref_mask_zyx = load_nifti_zyx_uint8(ref_202)
    ref_voxels = int(np.count_nonzero(ref_mask_zyx))
    check(ref_voxels == 12812 and ref_mask_zyx.shape == (120, 512, 512), 'VS-SEG-202 轴修正参考掩膜体素数=12812、形状=(120,512,512)')

    with tempfile.TemporaryDirectory() as tmp:
        work_root = Path(tmp)
        ini_path = work_root / 'settings.ini'
        project_dir = work_root / 'projects'
        export_dir = work_root / 'exports'
        worker_job_dir = work_root / 'attested_worker_job'
        project_dir.mkdir(parents=True, exist_ok=True)
        export_dir.mkdir(parents=True, exist_ok=True)

        identity = default_vs_t1_candidate_identity_provider(series_202)
        assert identity is not None
        card, req = identity
        prepared = prepare_vs_t1_image(req, series_202)
        staged = stage_vs_t1_worker_job(prepared, worker_job_dir)
        req_doc, image_cxyz = load_staged_worker_input(worker_job_dir)
        model_mask_xyz = np.zeros(image_cxyz.shape[1:], dtype=np.uint8)
        mx, my, mz = [d // 2 for d in model_mask_xyz.shape]
        model_mask_xyz[mx - 8:mx + 8, my - 8:my + 8, mz - 3:mz + 3] = 1
        write_worker_candidate(worker_job_dir, req_doc, model_mask_xyz)
        restored = verify_worker_candidate(staged, prepared, series_202)
        attested_rec = attested_candidate_record(staged, restored)

        # 负向反例：若缺失 candidate_origin，或标记为 reference-mask-fixture / ground-truth / manual，准入器立即拒绝
        for bad_rec_label, bad_rec in (
            ('missing_candidate_origin', {k: v for k, v in attested_rec.items() if k != 'candidate_origin'}),
            ('candidate_origin=reference-mask-fixture', {**attested_rec, 'candidate_origin': 'reference-mask-fixture'}),
            ('source=ground-truth', {**attested_rec, 'source': 'ground-truth'}),
            ('candidate_origin=manual', {**attested_rec, 'candidate_origin': 'manual'}),
        ):
            try:
                qualify_bound_candidate_mask(
                    card,
                    bad_rec,
                    series_202,
                    request=req,
                    prepared=prepared,
                )
                origin_rejected = False
            except CandidateAdmissionError as exc:
                origin_rejected = 'non_worker_candidate_origin' in exc.failed_gates
            check(
                origin_rejected,
                f'负向反例：{bad_rec_label} 的非 worker 来源掩膜被 non_worker_candidate_origin 拒绝',
            )

        bound = qualify_bound_candidate_mask(card, attested_rec, series_202, request=req, prepared=prepared)
        cand_voxels = int(np.count_nonzero(bound.mask_zyx))
        cand_npz_path = work_root / 'VS-SEG-202_attested_worker_candidate.npz'
        saved_npz = save_bound_candidate_npz(cand_npz_path, bound)
        reloaded = load_bound_candidate_npz(saved_npz, card, series_202, request=req, prepared=prepared)
        check(
            saved_npz.is_file()
            and cand_voxels == 1536
            and reloaded.mask_sha256 == bound.mask_sha256
            and bound.provenance.get('candidate_origin') == 'attested_vs_t1_worker'
            and bound.model_id == VS_SEG_CARD.model_id
            and bound.type_status == 'unknown'
            and bound.type_prediction is None,
            '经 stage_vs_t1_worker_job -> verify_worker_candidate -> attested_candidate_record 生成 VS-SEG-202 受控 worker 候选 .npz',
        )

        with patch.dict(os.environ, {'MUI_PROJECT_SETTINGS_INI': str(ini_path)}):
            viewer = MedicalViewer(
                data_dir=str(dicom_202),
                project_dir=str(project_dir),
                autosave=False,
                restore_recent=False,
            )
            viewer.export_dir = str(export_dir)
            viewer.show()
            QApplication.processEvents()

            check(
                viewer.candidate_identity_provider is default_vs_t1_candidate_identity_provider,
                'MedicalViewer 启动后默认配置 default_vs_t1_candidate_identity_provider（无任何测试桩注入）',
            )

            # 负向：在已确认的 VS-SEG-202 上尝试直接调用真实模型运行（protocol_test_only=False）仍被拒绝
            check(
                not viewer.start_candidate_mask_worker(VS_SEG_CARD, req, supervisor=None, protocol_test_only=False)
                and 'Model execution admission failed' in viewer._last_candidate_error,
                '候选载入准入不等于模型运行准入：直接请求真实模型运行仍被 product_execution_admission 拦截',
            )

            # 正向：通过界面对话框入口载入受控候选 .npz
            with patch('annotation_lab.QFileDialog.getOpenFileName', return_value=(str(saved_npz), '')):
                viewer.btn_load_candidate.click()
                QApplication.processEvents()

            doc = viewer.study_document
            sid = viewer.active_series_uid
            record = doc.series[sid]
            cand_version = viewer._last_candidate_version
            check(
                isinstance(cand_version, str)
                and cand_version.startswith('ai-')
                and cand_version in record.layers
                and viewer._display_layer_id == cand_version
                and record.layers[cand_version].readonly is True
                and int(np.count_nonzero(record.layers[cand_version].mask)) == cand_voxels
                and not record.working_mask.any()
                and viewer.btn_adopt_ai.isEnabled()
                and ('类型未知' in viewer.cb_layers.currentText() or 'type unknown' in viewer.cb_layers.currentText()),
                '点击 btn_load_candidate 按钮完成候选载入：进入只读复核图层（1536 体素、工作层未自动修改、明确显示类型未知）',
            )

            # 采用候选到工作层
            viewer.btn_adopt_ai.click()
            QApplication.processEvents()
            check(
                viewer._display_layer_id is None
                and record.active_layer_id == 'working-manual'
                and int(np.count_nonzero(viewer.volume_mask)) == cand_voxels,
                '点击“采用此 AI 版本为工作结果”后，working-manual 获得 1536 体素',
            )

            # 找到病灶所在切片并执行 1 体素画笔添加 + 1 体素橡皮擦除
            occupied_z = np.flatnonzero(np.any(viewer.volume_mask, axis=(1, 2)))
            z_target = int(occupied_z[len(occupied_z) // 2])
            ys, xs = np.nonzero(viewer.volume_mask[z_target])
            cy, cx = int(ys[len(ys) // 2]), int(xs[len(xs) // 2])

            for vid in (1, 2, 3):
                viewer.views[vid]['view'].brush_radius = 0
            # 找一个空体素画笔 +1
            add_y, add_x = 10, 10
            assert viewer.volume_mask[z_target, add_y, add_x] == 0
            viewer.current_3d_pos = [z_target, add_y, add_x]
            viewer.update_display()
            QApplication.processEvents()
            viewer.change_active_tool(TOOL_SEG_BRUSH)
            mapping_v1 = viewer.views[1].get('patient_plane')
            if mapping_v1 is not None:
                sx, sy, _ = mapping_v1.voxel_to_scene((z_target, add_y, add_x))
                pt_add = (sx + 0.5, sy + 0.5)
            else:
                pt_add = (float(add_x) + 0.5, float(add_y) + 0.5)
            viewer._capture_edit_context(1)
            viewer.handle_seg_paint(1, [pt_add], False)
            check(
                int(np.count_nonzero(viewer.volume_mask)) == cand_voxels + 1,
                'VS-SEG-202 采用后画笔单体素精修 (+1) 成功',
            )

            # 在病灶内擦除 1 个体素 (-1)
            viewer.current_3d_pos = [z_target, cy, cx]
            viewer.update_display()
            QApplication.processEvents()
            viewer.change_active_tool(TOOL_SEG_ERASE)
            mapping_v1 = viewer.views[1].get('patient_plane')
            if mapping_v1 is not None:
                ex, ey, _ = mapping_v1.voxel_to_scene((z_target, cy, cx))
                pt_erase = (ex + 0.5, ey + 0.5)
            else:
                pt_erase = (float(cx) + 0.5, float(cy) + 0.5)
            viewer._capture_edit_context(1)
            viewer.handle_seg_paint(1, [pt_erase], True)
            check(
                int(np.count_nonzero(viewer.volume_mask)) == cand_voxels
                and int(viewer.volume_mask[z_target, cy, cx]) == 0
                and int(np.count_nonzero(record.layers[cand_version].mask)) == cand_voxels,
                'VS-SEG-202 橡皮单体素擦除 (-1) 成功且只读候选图层保持原样',
            )

            # 3D 预览与 STL 导出
            dialog_stats = {'opened': False, 'rotated': False, 'stl_exported': False}

            def _drive_3d():
                dlg = next(
                    (w for w in QApplication.topLevelWidgets()
                     if isinstance(w, QDialog) and w.isVisible() and w.windowTitle().startswith('3D ·')),
                    None,
                )
                if dlg is None:
                    return
                dialog_stats['opened'] = True
                mv = dlg.findChild(MeshView)
                if mv is not None:
                    p0, p1 = QPointF(180.0, 180.0), QPointF(235.0, 145.0)
                    mv.mousePressEvent(QMouseEvent(
                        QMouseEvent.Type.MouseButtonPress, p0, mv.mapToGlobal(QPoint(180, 180)),
                        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                    ))
                    mv.mouseMoveEvent(QMouseEvent(
                        QMouseEvent.Type.MouseMove, p1, mv.mapToGlobal(QPoint(235, 145)),
                        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                    ))
                    mv.mouseReleaseEvent(QMouseEvent(
                        QMouseEvent.Type.MouseButtonRelease, p1, mv.mapToGlobal(QPoint(235, 145)),
                        Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                    ))
                    dialog_stats['rotated'] = (mv.azimuth != 30.0)
                for btn in dlg.findChildren(QPushButton):
                    if btn.text() in ('Export STL', '导出 STL'):
                        btn.click()
                        dialog_stats['stl_exported'] = True
                        break
                dlg.accept()

            with patch.object(QMessageBox, 'information', return_value=QMessageBox.Ok):
                QTimer.singleShot(50, _drive_3d)
                viewer.show_mesh3d()
            check(
                dialog_stats['opened'] and dialog_stats['rotated'] and dialog_stats['stl_exported'],
                'VS-SEG-202 精修后工作层完成 3D 表面重建、鼠标旋转与 STL 导出',
            )

            refined_snapshot = viewer.volume_mask.copy()
            check(viewer.save_project(), 'VS-SEG-202 保存 .miwproj 工程成功')
            viewer.close()
            viewer._project_settings.sync()
            QApplication.processEvents()

            # 普通启动自动恢复会话
            reopened = MedicalViewer(project_dir=str(project_dir), autosave=False, restore_recent=True)
            reopened.show()
            QApplication.processEvents()
            r_doc = reopened.study_document
            r_rec = r_doc.series[reopened.active_series_uid]
            check(
                cand_version in r_rec.layers
                and r_rec.layers[cand_version].readonly is True
                and np.array_equal(reopened.volume_mask, refined_snapshot)
                and len(r_doc.history) == 3,
                f'VS-SEG-202 普通启动重开完整恢复 {cand_version} 只读候选、working-manual 精修结果与 3 步 Undo 历史',
            )
            reopened._undo_mask_edit()
            reopened._undo_mask_edit()
            reopened._undo_mask_edit()
            check(
                not reopened.volume_mask.any()
                and int(np.count_nonzero(r_rec.layers[cand_version].mask)) == cand_voxels,
                f'VS-SEG-202 重开后连续 3 次 Undo 回退擦除→画笔→采用，工作层归零且 {cand_version} 完好',
            )
            reopened.close()
            QApplication.processEvents()


def test_supervisor_start_supersedes_active_job() -> None:
    print('\n[3. VSWorkerSupervisor.start() 共享抢占/作废语义验证]')
    s202 = read_series_directory(
        str(_ROOT / 'Annotation_Projects' / 'vs-seg-test-20260923' / 'rtutils-dicom' / 'case_202' / 't1')
    ).series[0]
    req = build_confirmed_vs_t1_request(s202)
    assert req is not None
    prepared = prepare_vs_t1_image(req, s202)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src_dir = root / 'kcl_source'
        src_dir.mkdir()
        weights_file = root / 'weights.zip'
        weights_file.write_bytes(b'placeholder')
        script = root / 'worker_script.py'
        script.write_text(
            f'import sys, time\n'
            f'from pathlib import Path\n'
            f'import numpy as np\n'
            f'sys.path.insert(0, {repr(str(_ROOT))})\n'
            f'from vs_seg_t1_worker import load_staged_worker_input, write_worker_candidate\n'
            f'job_dir = Path(sys.argv[sys.argv.index("--job-dir") + 1])\n'
            f'if "slow" in str(job_dir):\n'
            f'    time.sleep(5.0)\n'
            f'request, image = load_staged_worker_input(job_dir)\n'
            f'mask_xyz = np.zeros(tuple(int(v) for v in image.shape[1:]), dtype=np.uint8)\n'
            f'mask_xyz[0, 0, 0] = 1\n'
            f'write_worker_candidate(job_dir, request, mask_xyz)\n',
            encoding='utf-8',
        )

        staged_slow_1 = stage_vs_t1_worker_job(prepared, root / 'slow_1')
        staged_slow_2 = stage_vs_t1_worker_job(prepared, root / 'slow_2')
        staged_fast = stage_vs_t1_worker_job(prepared, root / 'fast_3')

        sup = VSWorkerSupervisor(
            python_executable=sys.executable,
            worker_script=script,
            kcl_source=src_dir,
            weights_path=weights_file,
            max_rss_bytes=512 * 1024 * 1024,
            rss_poll_interval_seconds=0.05,
            timeout_seconds=10.0,
            terminate_grace_seconds=0.1,
        )
        try:
            h1 = sup.start(staged_slow_1, case_token='case-A')
            time_waited = 0.0
            while h1._process is None and time_waited < 2.0:
                import time
                time.sleep(0.02)
                time_waited += 0.02
            # 不同 case_token 启动新任务 -> h1 被标为 stale，h2 启动
            h2 = sup.start(staged_slow_2, case_token='case-B')
            r1 = h1.wait(timeout=5.0)
            check(r1.status == 'stale', '共享 supervisor.start() 在不同 case_token 下将前序在途任务作废为 stale')

            # 相同 case_token 启动新任务 -> h2 被标为 cancelled，h3 启动并完成
            h3 = sup.start(staged_fast, case_token='case-B')
            r2 = h2.wait(timeout=5.0)
            r3 = h3.wait(timeout=5.0)
            check(
                r2.status == 'cancelled' and r3.status == 'succeeded',
                '共享 supervisor.start() 在相同 case_token 下取消前序任务 (cancelled) 并正常完成新任务 (succeeded)',
            )
        finally:
            sup.shutdown(wait=True)


def test_real_pkg_p4_00_vs_seg_203_ui_closed_loop() -> None:
    print('\n[4. 真实模型预测产物 VS-SEG-203 (PKG-P4-00) 正常界面载入 → 复核 → 采用 → 精修 → 3D → 保存重开闭环]')
    import csv
    import io
    import zipfile

    QApplication.instance() or QApplication(sys.argv[:1])
    dicom_203 = _ROOT / 'Annotation_Projects' / 'vs-seg-test-20260923' / 'rtutils-dicom' / 'case_203' / 't1'
    ref_203 = (
        _ROOT / 'Annotation_Projects' / 'vs-seg-test-20260923'
        / 'rtutils-reference-masks-axis-corrected' / 'case_203'
        / 'VS-SEG-203_T1_reference_rtutils_axis_corrected.nii.gz'
    )
    pkg00_dir = _ROOT / 'Annotation_Projects' / PKG_P4_00_REL_DIR
    real_npz_path = pkg00_dir / 'VS-SEG-203_bound_candidate.npz'
    real_npy_path = pkg00_dir / 'restored-candidate-mask-zyx.npy'
    real_run_path = pkg00_dir / 'run.json'
    real_metrics_path = pkg00_dir / 'metrics.json'

    check(
        real_npz_path.is_file()
        and real_npy_path.is_file()
        and real_run_path.is_file()
        and real_metrics_path.is_file(),
        'PKG-P4-00 VS-SEG-203 真实模型候选 .npz、还原 .npy、run.json 与 metrics.json 均已持久化在磁盘',
    )

    series_203 = read_series_directory(str(dicom_203)).series[0]
    id_203 = default_vs_t1_candidate_identity_provider(series_203)
    assert id_203 is not None
    card_203, req_203 = id_203
    prep_203 = prepare_vs_t1_image(req_203, series_203)
    qualified_npz_203 = load_bound_candidate_npz(
        real_npz_path, card_203, series_203, request=req_203, prepared=prep_203
    )
    ref_mask_zyx = load_nifti_zyx_uint8(ref_203)
    real_pred_zyx = np.load(real_npy_path, allow_pickle=False)
    run_doc = json.loads(real_run_path.read_text(encoding='utf-8'))
    pred_voxels = int(np.count_nonzero(real_pred_zyx))
    ref_voxels = int(np.count_nonzero(ref_mask_zyx))
    inter_voxels = int(np.count_nonzero((real_pred_zyx > 0) & (ref_mask_zyx > 0)))

    check(
        pred_voxels == 8449
        and ref_voxels == 8436
        and inter_voxels == 8189
        and not np.array_equal(real_pred_zyx, ref_mask_zyx)
        and np.array_equal(qualified_npz_203.mask_zyx, real_pred_zyx)
        and qualified_npz_203.candidate_origin == 'attested_vs_t1_worker'
        and run_doc['actual_candidate_mask_npy_sha256'] == SEALED_203_CANDIDATE_MASK_NPY_SHA256
        and run_doc['matches_sealed_20260924_candidate_mask_sha256'] is True,
        'VS-SEG-203 真实模型预测掩膜（8449 体素）与参考 RTSTRUCT（8436 体素，交集 8189）严格区分且与 2026-09-24 封存哈希逐位一致',
    )

    with tempfile.TemporaryDirectory() as tmp:
        work_root = Path(tmp)
        ini_path = work_root / 'settings.ini'
        project_dir = work_root / 'projects'
        export_dir = work_root / 'exports'
        project_dir.mkdir(parents=True, exist_ok=True)
        export_dir.mkdir(parents=True, exist_ok=True)

        with patch.dict(os.environ, {'MUI_PROJECT_SETTINGS_INI': str(ini_path)}):
            viewer = MedicalViewer(
                data_dir=str(dicom_203),
                project_dir=str(project_dir),
                autosave=False,
                restore_recent=False,
            )
            viewer._project_settings.setValue('directory', str(project_dir))
            viewer._project_settings.sync()
            viewer.export_dir = str(export_dir)
            viewer.show()
            QApplication.processEvents()

            check(
                viewer.candidate_identity_provider is default_vs_t1_candidate_identity_provider,
                'VS-SEG-203: MedicalViewer 使用默认产品 provider（无任何测试桩）',
            )

            # 1) 从正常界面点击“载入候选分割结果 (.npz)”载入 PKG-P4-00 真实模型产物
            with patch('annotation_lab.QFileDialog.getOpenFileName', return_value=(str(real_npz_path), '')):
                viewer.btn_load_candidate.click()
                QApplication.processEvents()

            doc = viewer.study_document
            sid = viewer.active_series_uid
            record = doc.series[sid]
            cand_version = viewer._last_candidate_version
            check(
                isinstance(cand_version, str)
                and cand_version.startswith('ai-')
                and cand_version in record.layers
                and viewer._display_layer_id == cand_version
                and record.layers[cand_version].readonly is True
                and np.array_equal(record.layers[cand_version].mask, real_pred_zyx)
                and int(np.count_nonzero(record.layers[cand_version].mask)) == 8449
                and not record.working_mask.any()
                and viewer.btn_adopt_ai.isEnabled()
                and ('类型未知' in viewer.cb_layers.currentText() or 'type unknown' in viewer.cb_layers.currentText()),
                'VS-SEG-203: 正常界面载入 PKG-P4-00 真实模型 .npz 进入只读复核图层（8449 体素、工作层未自动修改、类型未知）',
            )

            # 2) 显式采用 -> Undo 撤回采用 -> 再次采用
            viewer.btn_adopt_ai.click()
            QApplication.processEvents()
            check(
                viewer._display_layer_id is None
                and record.active_layer_id == 'working-manual'
                and np.array_equal(viewer.volume_mask, real_pred_zyx)
                and int(np.count_nonzero(viewer.volume_mask)) == 8449,
                'VS-SEG-203: 点击采用后 working-manual 获得真实模型预测的 8449 体素',
            )
            viewer._undo_mask_edit()
            QApplication.processEvents()
            check(
                not viewer.volume_mask.any()
                and int(np.count_nonzero(record.layers[cand_version].mask)) == 8449,
                'VS-SEG-203: 采用操作可经 Undo 完整撤回至空工作层，只读真实候选层保持 8449 体素',
            )
            viewer.cb_layers.setCurrentIndex(viewer.cb_layers.findData(cand_version))
            QApplication.processEvents()
            viewer.btn_adopt_ai.click()
            QApplication.processEvents()
            check(
                int(np.count_nonzero(viewer.volume_mask)) == 8449,
                'VS-SEG-203: 重新选择候选层并再次点击采用恢复 8449 体素',
            )

            # 3) 在真实病灶中心切片上做 1 体素画笔添加 (+1 -> 8450) 与 1 体素橡皮擦除 (-1 -> 8449)
            occupied_z = np.flatnonzero(np.any(viewer.volume_mask, axis=(1, 2)))
            z_target = int(occupied_z[len(occupied_z) // 2])
            ys, xs = np.nonzero(viewer.volume_mask[z_target])
            cy, cx = int(ys[len(ys) // 2]), int(xs[len(xs) // 2])

            for vid in (1, 2, 3):
                viewer.views[vid]['view'].brush_radius = 0
            add_y, add_x = 12, 12
            assert viewer.volume_mask[z_target, add_y, add_x] == 0
            viewer.current_3d_pos = [z_target, add_y, add_x]
            viewer.update_display()
            QApplication.processEvents()
            viewer.change_active_tool(TOOL_SEG_BRUSH)
            mapping_v1 = viewer.views[1].get('patient_plane')
            if mapping_v1 is not None:
                sx, sy, _ = mapping_v1.voxel_to_scene((z_target, add_y, add_x))
                pt_add = (sx + 0.5, sy + 0.5)
            else:
                pt_add = (float(add_x) + 0.5, float(add_y) + 0.5)
            viewer._capture_edit_context(1)
            viewer.handle_seg_paint(1, [pt_add], False)
            check(
                int(np.count_nonzero(viewer.volume_mask)) == 8450
                and int(viewer.volume_mask[z_target, add_y, add_x]) == 1,
                'VS-SEG-203: 真实模型采用结果上画笔单体素精修 (+1 -> 8450) 成功',
            )

            viewer.current_3d_pos = [z_target, cy, cx]
            viewer.update_display()
            QApplication.processEvents()
            viewer.change_active_tool(TOOL_SEG_ERASE)
            mapping_v1 = viewer.views[1].get('patient_plane')
            if mapping_v1 is not None:
                ex, ey, _ = mapping_v1.voxel_to_scene((z_target, cy, cx))
                pt_erase = (ex + 0.5, ey + 0.5)
            else:
                pt_erase = (float(cx) + 0.5, float(cy) + 0.5)
            viewer._capture_edit_context(1)
            viewer.handle_seg_paint(1, [pt_erase], True)
            check(
                int(np.count_nonzero(viewer.volume_mask)) == 8449
                and int(viewer.volume_mask[z_target, cy, cx]) == 0
                and np.array_equal(record.layers[cand_version].mask, real_pred_zyx),
                'VS-SEG-203: 真实模型采用结果上橡皮单体素擦除 (-1 -> 8449) 成功且只读候选层完好无损',
            )

            # 4) 真实 3D 重建、鼠标旋转交互与 STL 导出
            dialog_stats = {'opened': False, 'rotated': False, 'stl_exported': False}

            def _drive_3d_203():
                dlg = next(
                    (w for w in QApplication.topLevelWidgets()
                     if isinstance(w, QDialog) and w.isVisible() and w.windowTitle().startswith('3D ·')),
                    None,
                )
                if dlg is None:
                    return
                dialog_stats['opened'] = True
                mv = dlg.findChild(MeshView)
                if mv is not None:
                    p0, p1 = QPointF(180.0, 180.0), QPointF(240.0, 140.0)
                    mv.mousePressEvent(QMouseEvent(
                        QMouseEvent.Type.MouseButtonPress, p0, mv.mapToGlobal(QPoint(180, 180)),
                        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                    ))
                    mv.mouseMoveEvent(QMouseEvent(
                        QMouseEvent.Type.MouseMove, p1, mv.mapToGlobal(QPoint(240, 140)),
                        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                    ))
                    mv.mouseReleaseEvent(QMouseEvent(
                        QMouseEvent.Type.MouseButtonRelease, p1, mv.mapToGlobal(QPoint(240, 140)),
                        Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                    ))
                    dialog_stats['rotated'] = (mv.azimuth != 30.0)
                for btn in dlg.findChildren(QPushButton):
                    if btn.text() in ('Export STL', '导出 STL'):
                        btn.click()
                        dialog_stats['stl_exported'] = True
                        break
                dlg.accept()

            with patch.object(QMessageBox, 'information', return_value=QMessageBox.Ok):
                QTimer.singleShot(50, _drive_3d_203)
                viewer.show_mesh3d()
            stl_files = list(export_dir.glob('*.stl'))
            check(
                dialog_stats['opened']
                and dialog_stats['rotated']
                and dialog_stats['stl_exported']
                and len(stl_files) >= 1,
                'VS-SEG-203: 真实模型精修结果完成 3D 表面重建、鼠标旋转交互与 STL 导出',
            )

            # 5) 导出工作层 .npz 并保存 .miwproj 工程包
            working_npz_path = export_dir / 'VS-SEG-203_working_lesion.npz'
            with patch.object(QMessageBox, 'information', return_value=QMessageBox.Ok):
                exported_ok = viewer.export_working_mask(str(working_npz_path))
            check(exported_ok and working_npz_path.is_file(), 'VS-SEG-203: 导出精修后工作层独立 .npz 成功')

            refined_snapshot = viewer.volume_mask.copy()
            check(viewer.save_project(), 'VS-SEG-203: 保存 .miwproj 工程包成功')
            project_path = Path(doc.project_path)
            with zipfile.ZipFile(project_path) as zf:
                summary_rows = list(csv.DictReader(io.StringIO(zf.read('summary.csv').decode('utf-8'))))
            lesion_rows = [r for r in summary_rows if r['layer_id'] in (cand_version, 'working-manual')]
            check(
                len(lesion_rows) == 2
                and all(r['type_status'] == 'unknown' and r['type_prediction'] == '' for r in lesion_rows),
                'VS-SEG-203: .miwproj summary.csv 中只读候选与工作层的 type_status 均为 unknown、无伪造瘤种',
            )
            viewer.close()
            viewer._project_settings.sync()
            QApplication.processEvents()

            # 6a) 跨进程直接执行正式入口 `python main.py` 验证恢复真实模型候选层、精修工作层与 Undo
            import subprocess
            site_dir = work_root / 'site_hook'
            site_dir.mkdir(parents=True, exist_ok=True)
            (site_dir / 'sitecustomize.py').write_text(
                'import json, numpy as np\n'
                'from PySide6.QtWidgets import QApplication, QMessageBox\n'
                'QMessageBox.warning = staticmethod(lambda *a, **k: QMessageBox.Ok)\n'
                'QMessageBox.information = staticmethod(lambda *a, **k: QMessageBox.Ok)\n'
                'QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.No)\n'
                'def _inspect_and_exit(app=None):\n'
                '    inst = QApplication.instance()\n'
                '    inst.processEvents()\n'
                '    v = [w for w in inst.topLevelWidgets() if type(w).__name__ == "MedicalViewer"][0]\n'
                '    doc = v.study_document\n'
                '    rec = doc.series[v.active_series_uid]\n'
                f'    cand_layer = rec.layers[{repr(cand_version)}]\n'
                '    out = {\n'
                '        "cand_readonly": bool(cand_layer.readonly),\n'
                '        "cand_voxels": int(np.count_nonzero(cand_layer.mask)),\n'
                '        "cand_type_status": cand_layer.provenance.get("type_status"),\n'
                '        "working_voxels_before_undo": int(np.count_nonzero(v.volume_mask)),\n'
                '        "history_len": len(doc.history),\n'
                '    }\n'
                '    v._autosave_enabled = False\n'
                '    v.close()\n'
                '    inst.processEvents()\n'
                '    print("MAIN_PY_RESTORE:" + json.dumps(out), flush=True)\n'
                '    return 0\n'
                'QApplication.exec = _inspect_and_exit\n',
                encoding='utf-8',
            )
            sub_env = os.environ.copy()
            sub_env['QT_QPA_PLATFORM'] = 'offscreen'
            sub_env['MUI_PROJECT_SETTINGS_INI'] = str(ini_path)
            sub_env['PYTHONPATH'] = f'{site_dir}{os.pathsep}{_ROOT}'
            proc = subprocess.run(
                [sys.executable, str(_ROOT / 'main.py')],
                cwd=str(_ROOT),
                env=sub_env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            assert proc.returncode == 0, (
                f'main.py exited with {proc.returncode}:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}'
            )
            marker_line = next(
                line for line in proc.stdout.splitlines() if line.startswith('MAIN_PY_RESTORE:')
            )
            main_py_info = json.loads(marker_line.split('MAIN_PY_RESTORE:', 1)[1])
            check(
                main_py_info['cand_readonly'] is True
                and main_py_info['cand_voxels'] == 8449
                and main_py_info['cand_type_status'] == 'unknown'
                and main_py_info['working_voxels_before_undo'] == 8449
                and main_py_info['history_len'] == 3,
                'VS-SEG-203: 跨进程直接执行正式入口 `python main.py` 完整恢复真实模型候选层（8449 体素）、精修工作层与 3 步历史',
            )

            # 6b) 进程内普通启动自动恢复会话并逐步 Undo
            reopened = MedicalViewer(project_dir=str(project_dir), autosave=False, restore_recent=True)
            reopened.show()
            QApplication.processEvents()
            r_doc = reopened.study_document
            r_rec = r_doc.series[reopened.active_series_uid]
            check(
                cand_version in r_rec.layers
                and r_rec.layers[cand_version].readonly is True
                and np.array_equal(r_rec.layers[cand_version].mask, real_pred_zyx)
                and np.array_equal(reopened.volume_mask, refined_snapshot)
                and len(r_doc.history) == 3,
                f'VS-SEG-203: 普通启动重开完整恢复 {cand_version} 真实模型只读候选（8449 体素）、精修工作层与 3 步 Undo 历史',
            )
            reopened._undo_mask_edit()
            check(int(np.count_nonzero(reopened.volume_mask)) == 8450, 'VS-SEG-203: 重开后第 1 次 Undo 回退橡皮擦除 (-> 8450)')
            reopened._undo_mask_edit()
            check(int(np.count_nonzero(reopened.volume_mask)) == 8449, 'VS-SEG-203: 重开后第 2 次 Undo 回退画笔添加 (-> 8449)')
            reopened._undo_mask_edit()
            check(
                not reopened.volume_mask.any()
                and np.array_equal(r_rec.layers[cand_version].mask, real_pred_zyx),
                f'VS-SEG-203: 重开后第 3 次 Undo 回退采用操作，工作层归零且 {cand_version} 真实模型候选层完好',
            )
            reopened.close()
            QApplication.processEvents()


def test_real_pkg_p4_01_vs_seg_240_and_ledger_45_audit() -> None:
    print('\n[5. 真实模型预测产物 VS-SEG-240 (PKG-P4-01) 磁盘产物、指标与 45/45 阳性留出账本封存核查]')
    pkg01_dir = _ROOT / 'Annotation_Projects' / PKG_P4_01_REL_DIR
    real_npz_path = pkg01_dir / 'VS-SEG-240_bound_candidate.npz'
    real_npy_path = pkg01_dir / 'restored-candidate-mask-zyx.npy'
    real_run_path = pkg01_dir / 'run.json'
    real_metrics_path = pkg01_dir / 'metrics.json'
    ledger_45_path = _ROOT / 'Annotation_Projects' / 'goal-20261024' / 'P4-vs-seg-audit-01' / 'ledger_45_of_45.json'

    check(
        real_npz_path.is_file()
        and real_npy_path.is_file()
        and real_run_path.is_file()
        and real_metrics_path.is_file()
        and ledger_45_path.is_file(),
        'PKG-P4-01 VS-SEG-240 真实模型候选 .npz、还原 .npy、run.json、metrics.json 与 ledger_45_of_45.json 均已持久化在磁盘',
    )

    run_doc = json.loads(real_run_path.read_text(encoding='utf-8'))
    metrics_doc = json.loads(real_metrics_path.read_text(encoding='utf-8'))
    ledger_doc = json.loads(ledger_45_path.read_text(encoding='utf-8'))
    pred_arr = np.load(real_npy_path, allow_pickle=False)

    check(
        run_doc['schema'] == PKG_P4_01_SCHEMA
        and run_doc['case'] == 'VS-SEG-240'
        and run_doc['case_number'] == 240
        and run_doc['status'] == 'succeeded_artifact_verified'
        and run_doc['exit_code'] == 0
        and run_doc['max_attempts'] == 1
        and run_doc['no_retry'] is True
        and run_doc['device'] == 'cpu'
        and run_doc['threads'] == 1
        and run_doc['reference_read_before_inference'] is False
        and run_doc['reference_read_after_verified_success'] is True
        and run_doc['product_execution_admission'] is False
        and run_doc['lesion_type_admission'] is False
        and run_doc['completing_45_of_45_ledger_auto_closes_gates'] is False
        and run_doc['source_binding_sha256'] == SEALED_240_SOURCE_BINDING_SHA256
        and run_doc['input_sha256'] == SEALED_240_INPUT_SHA256
        and run_doc['reference_sha256'] == SEALED_240_REFERENCE_MASK_SHA256
        and run_doc['candidate_voxels'] == 13460
        and run_doc['candidate_origin'] == 'attested_vs_t1_worker'
        and run_doc['type_status'] == 'unknown'
        and int(run_doc['sampled_peak_rss_bytes']) < 16 * 1024**3
        and run_doc['inference_wall_seconds'] < 900.0,
        'PKG-P4-01 run.json 严格满足单次执行、CPU 单线程、资源限制与准入门全关闭契约',
    )

    check(
        metrics_doc['prediction_voxels'] == 13460
        and metrics_doc['reference_voxels'] == 12446
        and metrics_doc['intersection_voxels'] == 12091
        and abs(metrics_doc['dice'] - 0.9334517100285649) < 1e-12
        and abs(metrics_doc['hd95_mm'] - 1.23046875) < 1e-12
        and metrics_doc['prediction_false_positive_components_26'] == 0
        and metrics_doc['reference_components_not_overlapping_prediction_26'] == 0
        and pred_arr.shape == (120, 512, 512)
        and int(np.count_nonzero(pred_arr)) == 13460,
        'PKG-P4-01 metrics.json 真实模型评测指标：Dice=0.9335, HD95=1.2305 mm, 0 漏检, 0 假阳连通域',
    )

    # 验证 VS-SEG-240 真实模型候选 .npz 能通过默认产品 provider 与 live DICOM 完整解析
    dicom_240 = _ROOT / 'Annotation_Projects' / 'vs-seg-test-20260923' / 'rtutils-dicom' / 'case_240' / 't1'
    series_240 = read_series_directory(str(dicom_240)).series[0]
    id_240 = default_vs_t1_candidate_identity_provider(series_240)
    assert id_240 is not None
    card_240, req_240 = id_240
    prep_240 = prepare_vs_t1_image(req_240, series_240)
    qualified_npz_240 = load_bound_candidate_npz(
        real_npz_path, card_240, series_240, request=req_240, prepared=prep_240
    )
    check(
        qualified_npz_240.candidate_origin == 'attested_vs_t1_worker'
        and qualified_npz_240.type_status == 'unknown'
        and qualified_npz_240.type_prediction is None
        and np.array_equal(qualified_npz_240.mask_zyx, pred_arr)
        and qualified_npz_240.provenance.get('requires_review') is True
        and qualified_npz_240.provenance.get('auto_adopted') is False,
        'VS-SEG-240 真实模型 .npz 经 default_vs_t1_candidate_identity_provider 成功校验并装载',
    )

    # 验证 45/45 阳性留出账本
    check(
        ledger_doc['schema'] == LEDGER_45_SCHEMA
        and ledger_doc['status'] == 'SEALED_45_OF_45_POSITIVE_HELD_OUT_LEDGER_GATES_REMAIN_CLOSED'
        and ledger_doc['package_id'] == 'PKG-P4-02'
        and ledger_doc['held_out_batch_cases_count'] == 45
        and ledger_doc['completed_valid_cases_count'] == 45
        and ledger_doc['pilot_case_excluded_from_45_batch'] == 'VS-SEG-202'
        and ledger_doc['quarantined_training_overlap_cases_excluded'] == ['VS-SEG-002', 'VS-SEG-003']
        and ledger_doc['completing_45_of_45_ledger_auto_closes_gates'] is False
        and ledger_doc['product_execution_admission'] is False
        and ledger_doc['lesion_type_admission'] is False
        and len(ledger_doc['cases']) == 45
        and len({c['case_number'] for c in ledger_doc['cases']}) == 45
        and ledger_doc['summary_45_cases']['completed_cases_count'] == 45
        and ledger_doc['summary_45_cases']['source_grid_restore_verified_count'] == 45
        and ledger_doc['summary_45_cases']['missed_reference_components_total'] == 0
        and abs(ledger_doc['summary_45_cases']['dice']['mean'] - 0.9391182443138458) < 1e-12
        and abs(ledger_doc['summary_45_cases']['dice']['median'] - 0.9436989498249708) < 1e-12
        and abs(ledger_doc['summary_45_cases']['hd95_mm']['median'] - 0.8203125) < 1e-12,
        '45/45 留出阳性账本完整封存：45/45 例恢复全部验证、0 漏检、Dice 中位数 0.9437、准入门全部保持关闭',
    )


def test_p5_readonly_audit_and_lesion_type_contracts() -> None:
    print('\n[6. P5 逐病灶具体肿瘤类型识别（Lesion-Level Tumor Type）只读核查与绑定契约验证]')
    report = audit_p5_lesion_type_readonly(_ROOT)
    check(
        report['schema'] == P5_READONLY_AUDIT_SCHEMA
        and report['status'] == 'PASS_READONLY_AUDIT_LESION_TYPE_ADMISSION_GATED',
        'audit_p5_lesion_type_readonly 完成全量只读核查并返回 PASS_READONLY_AUDIT_LESION_TYPE_ADMISSION_GATED',
    )

    sb = report['scope_boundaries_enforced']
    check(
        sb['new_downloads_executed'] is False
        and sb['model_training_executed'] is False
        and sb['real_model_inference_executed_this_invocation'] is False
        and sb['historical_pkg_p4_04a_real_forward_executed'] is True
        and sb['lesion_type_admission_opened'] is False
        and '类型待确认' in sb['ui_fallback_for_all_current_candidates'],
        'P5 边界严格执行：无新下载、无训练、无未授权推理、病灶类型准入门保持关闭、界面回退显示类型待确认',
    )

    comps = {c['component_id']: c for c in report['local_candidate_components']}
    check(
        len(comps) == 4
        and comps['kcl-bmeis-vs-seg-unet2d5-att-hard-t1']['lesion_type_admission'] is False
        and comps['raidionics-mri-meningioma-onnx-v12']['lesion_type_admission'] is False
        and comps['mlinslab-neurovfm-encoder-and-dx-mri']['lesion_type_admission'] is False
        and comps['microsoft-biomedparse-v2']['lesion_type_admission'] is False,
        '现有 4 个本地/研究组件的 lesion_type_admission 全部为 False（单目标分割器或检查级信号）',
    )

    # 历史 SEG 显示词与固定临床病理冲突；不能把该重叠当作胶质瘤 OOD。
    raid_remind = comps['raidionics-mri-meningioma-onnx-v12']['exploratory_local_evidence']['remind_017_meningioma_case']
    check(
        raid_remind['clinical_histopathology'] == 'Atypical meningioma'
        and raid_remind['clinical_who_grade'] == '2'
        and raid_remind['seg_display_label'] == 'Glioma'
        and raid_remind['predicted_foreground_voxels'] == 168
        and abs(raid_remind['overlap_dice_with_seg'] - 0.5808695652173913) < 1e-12
        and 'cannot prove glioma OOD' in raid_remind['finding'],
        'Raidionics 017 重叠数值保留；临床脑膜瘤病理优先于冲突 SEG 显示词，不支持胶质瘤 OOD 结论',
    )

    # 验证 NeuroVFM 检查级池化共激活与机制事实
    nv = comps['mlinslab-neurovfm-encoder-and-dx-mri']
    s002 = nv['empirical_study_level_coactivation_on_vs_cases']['VS-SEG-002']
    s003 = nv['empirical_study_level_coactivation_on_vs_cases']['VS-SEG-003']
    check(
        s002['schwannoma'] > 0.99
        and s002['meningioma'] > 0.83
        and s003['schwannoma'] > 0.99
        and s003['meningioma'] > 0.97
        and nv['technical_mechanism_analysis']['has_patch_level_mlp_logits'] is True,
        'NeuroVFM 检查级池化在 VS 病例上同时高分共激活 schwannoma 与 meningioma，证明未校准检查级分数不能直接作为病灶类型',
    )

    # 验证本地数据集与类别覆盖现状
    dsets = report['local_datasets_and_class_coverage']
    check(
        dsets['vestibular_schwannoma_cet1']['held_out_test_cases_count'] == 46
        and dsets['meningioma_cet1']['archive_total_cases'] == 500
        and dsets['glioma_cet1']['cases_count'] == 15
        and dsets['glioma_cet1']['data_stage'] == 'data_prepared_not_trained'
        and dsets['glioma_cet1']['source_label_confounding'] is True
        and dsets['remind_017_clinical_meningioma']['clinical_histopathology'] == 'Atypical meningioma'
        and dsets['negative_tumor_free_cet1']['cases_count'] == 0,
        '本地数据集覆盖：VS 46 留出、脑膜瘤 500 归档、胶质瘤 15 已准备未训练、健康阴性 0',
    )

    # 验证绑定契约与负向反例
    binding_ver = report['result_identity_and_binding_verification']
    check(
        binding_ver['all_real_cards_rejected_for_lesion_type'] is True
        and len(binding_ver['negative_controls_verified']) == 15
        and all(nc['rejected'] is True for nc in binding_ver['negative_controls_verified']),
        'qualify_lesion_type_prediction 严格执行 15 项负向反例（拒绝 study_signal、最高分、prompt、目标名，要求四重绑定）',
    )

    # 验证提出的后续可执行包
    pkgs = {p['package_id']: p for p in report['next_verification_packages']}
    check(
        len(pkgs) == 3
        and 'PKG-P4-04A' in pkgs
        and 'PKG-P5-01A' in pkgs
        and 'PKG-P5-02' in pkgs
        and all(p['authorized_in_current_turn'] is False for p in pkgs.values())
        and pkgs['PKG-P4-04A']['status'] == 'HISTORICAL_COMPLETED_AUTHORIZATION_CONSUMED'
        and pkgs['PKG-P4-04A']['authorization_consumed'] is True
        and all(pkgs[p]['requires_user_authorization'] is True for p in ('PKG-P5-01A', 'PKG-P5-02')),
        'PKG-P4-04A 历史执行已完成且单次授权已用完；P5 后续包仍未获授权',
    )


def test_p4_a_ood_precheck_and_p5_c_classification_feasibility():
    """验证 P4-A 跨瘤种 OOD 实际研究适配路径预检、真实无前向空间还原与 P5-C 分类可行性设计。"""
    ood_res = audit_p4_ood_input_contracts(_ROOT)
    feas_res = audit_p5_classification_feasibility(_ROOT)

    # 1. ReMIND-017 临床脑膜瘤；研究空间适配检查仍成立。
    remind = ood_res['candidate_cases_precheck']['remind_017']
    remind_prod = remind['product_admission_path']
    remind_res = remind['research_adaptation_path']
    remind_marker = remind_res['asymmetric_synthetic_marker_verification']
    check(
        remind['tumor_type'] == 'meningioma'
        and remind['clinical_histopathology'] == 'Atypical meningioma'
        and remind['clinical_who_grade'] == '2'
        and remind['reference_ground_truth']['label'] == 'Glioma'
        and 'not clinical pathology' in remind['reference_ground_truth']['label_role']
        and remind['modality'] == 'MR'
        and remind['matrix_shape_zyx'] == [176, 256, 224]
        and remind_prod['status'] == 'REJECTED_BY_PRODUCT_ADMISSION'
        and remind['product_verdict'] == 'UNSUPPORTED'
        and remind['research_verdict'] == 'PASS_RESEARCH_INPUT'
        and 'geometry' in remind_prod['failed_gates']
        and len(remind_prod['failure_reasons']) == 2
        and remind_res['status'] == 'PASS_RESEARCH_ADAPTATION_VERIFIED'
        and remind_res['no_forward_preprocessing']['model_cxyz_shape'] == [1, 224, 256, 176]
        and remind_res['spatial_restoration_round_trip']['max_absolute_voxel_diff'] == 0.0
        and remind_res['spatial_restoration_round_trip']['bit_identical_restoration'] is True
        and remind_marker['bit_identical_restoration'] is True
        and remind_marker['independent_of_ground_truth'] is True
        and remind['precheck_verdict'] == 'APPLICABLE_UNDER_RESEARCH_BOUNDED_MR_ADAPTER',
        'ReMIND-017 临床脑膜瘤预检：产品路径拒绝；研究路径无前向空间还原仍为 0 残差 bit-identical',
    )

    # 2. 验证 A: BraTS-MEN-RT 6例脑膜瘤产品格式拒绝与研究适配路径无前向还原
    brats = ood_res['candidate_cases_precheck']['brats_men_rt_6_meningioma']
    check(
        len(brats) == 6
        and all(c['product_admission_path']['status'] == 'REJECTED_BY_PRODUCT_ADMISSION' for c in brats)
        and all(c['product_verdict'] == 'UNSUPPORTED' for c in brats)
        and all(c['research_verdict'] == 'PASS_RESEARCH_INPUT' for c in brats)
        and all(c['product_admission_path']['failed_gates'] == ['format_rejection'] for c in brats)
        and all(c['research_adaptation_path']['status'] == 'PASS_RESEARCH_ADAPTATION_VERIFIED' for c in brats)
        and all(c['research_adaptation_path']['spatial_restoration_round_trip']['max_absolute_voxel_diff'] == 0 for c in brats)
        and all(c['research_adaptation_path']['spatial_restoration_round_trip']['restoration_dice_with_ground_truth'] == 1.0 for c in brats)
        and all(c['research_adaptation_path']['asymmetric_synthetic_marker_verification']['bit_identical_restoration'] is True for c in brats)
        and all(c['precheck_verdict'] == 'APPLICABLE_UNDER_NIFTI_RESEARCH_ADAPTER' for c in brats),
        'BraTS 6例脑膜瘤预检：记录产品路径 DICOM 格式拒绝；研究适配路径无前向空间还原与非对称合成标记全部 bit-identical',
    )

    # 3. 验证 A: 健康阴性对照缺口真实记录与已知坏例负向拒识
    neg = ood_res['candidate_cases_precheck']['healthy_negative_controls']
    bad_control = ood_res['candidate_cases_precheck']['known_bad_input_control']
    check(
        neg['cases_count'] == 0
        and neg['status'] == 'MISSING_ON_LOCAL_DISK'
        and neg['product_verdict'] == 'UNSUPPORTED'
        and neg['research_verdict'] == 'UNSUPPORTED'
        and neg['precheck_verdict'] == 'NOT_APPLICABLE_CURRENTLY_ABSENT'
        and '未存放任何健康无瘤' in neg['failure_reason']
        and bad_control['status'] == 'FAILED'
        and bad_control['research_verdict'] == 'FAILED'
        and len(bad_control['failure_reasons']) >= 2,
        '健康无瘤 ceT1 阴性对照缺口如实记录；已知退化坏例（NaN/std=0）被研究适配路径严格判定为 FAILED 拒绝',
    )

    # 4. 验证 A: 修正全零输出解释，明确性能、样本量、阈值为待验证项
    zero_corr = ood_res['zero_output_scientific_correction']
    pending_items = zero_corr['explicit_pending_verification_items']
    check(
        '未激活' in zero_corr['corrected_scientific_framing']
        and len(zero_corr['potential_causes_of_non_activation']) == 3
        and 'pending_item_1_performance' in pending_items
        and 'pending_item_2_sample_size' in pending_items
        and 'pending_item_3_threshold' in pending_items,
        '修正全零输出解释：全零仅为默认未校准阈值下的非激活，将模型性能、统计样本量与判定阈值严格列为待验证项',
    )

    # 5. 历史 7 例运行包已执行，单次授权已消耗。
    pkg_a = ood_res['frozen_executable_package_specification']
    reqs = pkg_a['unbundled_future_authorization_requests']
    check(
        pkg_a['package_id'] == 'PKG-P4-04A'
        and pkg_a['specification_version'] == 'v2'
        and len(pkg_a['cases']) == 7
        and pkg_a['authorized_in_current_turn'] is False
        and pkg_a['requires_user_authorization'] is False
        and pkg_a['pipeline_status'] == 'HISTORICAL_COMPLETED_AUTHORIZATION_CONSUMED'
        and 'executable_command' not in pkg_a
        and len([c for c in pkg_a['cases'] if c['pathology'] == 'meningioma']) == 7
        and pkg_a['resource_limits']['threads'] == 1
        and pkg_a['resource_limits']['sampled_process_group_rss_stop_bytes'] == 16 * 1024**3
        and len(pkg_a['fail_stop_conditions']) == 3
        and len(reqs) == 2
        and 'request_1_pkg_p4_04a_real_forward_inference' not in reqs
        and all(not r['currently_authorized'] for r in reqs.values()),
        'PKG-P4-04A v2 保留历史 7 例规范与资源线，但不再提供可复用执行命令或待授权状态',
    )

    # 6. 验证 C: 分类数据来源混杂的处理方案（四支柱与方法学状态）
    hetero = feas_res['heterogeneous_data_handling_scheme']
    pillars = hetero['four_pillar_technical_solution']
    check(
        'Shortcut Learning' in hetero['core_challenge']
        and hetero['methodological_status'] == '待验证策略（需在开发验证集上实测评估，不保证强制消除所有混杂）'
        and len(pillars) == 4
        and 'pillar_1_physical_space_standardization' in pillars
        and 'pillar_2_intensity_harmonization' in pillars
        and 'pillar_3_anti_shortcut_context_suppression' in pillars
        and 'pillar_4_cross_site_stratification_and_abstention' in pillars,
        'C 数据来源混杂处理方案：标明待验证策略、各向同性重采样、颅脑掩膜分位数归一化、病灶周围背景扰动掩蔽、多中心分层与开集能量拒识',
    )

    # 7. 验证 C: 数据与标签缺口量化（含病理、放疗GTV元数据核对与来源引用）
    gaps = feas_res['data_gap_quantification']
    check(
        '10.7937/TCIA.2019.85xip3fu' in gaps['vestibular_schwannoma']['source_citation']
        and gaps['vestibular_schwannoma']['held_out_test_cases_quarantined'] == 45
        and gaps['vestibular_schwannoma']['status'] == 'HELD_OUT_TEST_PROTECTED_CANNOT_BE_USED_FOR_TRAINING'
        and gaps['meningioma']['local_archive_cases'] == 500
        and gaps['meningioma']['local_archive_bytes'] == 11311988527
        and gaps['meningioma']['grade_distribution']['WHO_Grade_1'] == 169
        and 'pre_postoperative_status' in gaps['meningioma']['missing_metadata']
        and 'gross_tumor_vs_gtv_boundary' in gaps['meningioma']['missing_metadata']
        and gaps['glioma']['local_cases'] == 15
        and gaps['glioma']['status'] == 'PREPARED_UNTRAINED_SOURCE_CONFOUNDED'
        and gaps['glioma']['cohort_records'] == 45
        and gaps['glioma']['source_only_validation']['correct'] == 15
        and gaps['glioma']['source_label_confounding'] is True
        and gaps['brain_metastasis']['local_cases'] == 0
        and gaps['brain_metastasis']['status'] == 'BLOCKED_ABSENT_NO_DATA_SOURCE_IN_INITIAL_PHASE'
        and gaps['healthy_negative_controls']['local_cases'] == 0,
        'C 数据缺口量化：45例 VS 留出禁用、脑膜瘤 GTV 边界局限、胶质瘤15例与45例 cohort 已准备但未训练且来源混杂',
    )

    # 8. 验证 C: 患者级划分方案（去重门与防泄漏复合键）、候选数据组合核查与固定 3D ROI 分类头
    split = feas_res['patient_level_split_feasibility']
    combos = feas_res['candidate_dataset_combinations_audit']
    crit = feas_res['draft_evaluation_and_stopping_criteria']
    arch = feas_res['fixed_3d_roi_classifier_architecture']
    check(
        split['core_principle'] == 'STRICT_PATIENT_LEVEL_SPLITTING_NO_DATA_LEAKAGE'
        and split['composite_grouping_key_pattern'] == "f'{dataset_namespace}::{patient_id}'"
        and split['cross_dataset_deduplication_gate']['status'] == 'MANDATORY_GATE_PENDING_BEFORE_SPLIT'
        and split['proposed_meningioma_split_plan']['estimated_case_counts'] == {'train': 300, 'val': 100, 'test': 100}
        and len(combos) == 3
        and combos['candidate_combination_1_recommended']['status'] == 'RECOMMENDED_MULTICLASS_ROUTE'
        and combos['candidate_combination_1_recommended']['closed_set_classes'] == ['vestibular_schwannoma', 'meningioma', 'glioma']
        and combos['candidate_combination_2_backup']['status'] == 'BACKUP_BINARY_CPA_ROUTE'
        and combos['candidate_combination_3_minimal_poc']['status'] == 'CANNOT_CLOSE_STATISTICAL_TRAINING_FEASIBILITY'
        and len(crit['closed_set_evaluation_metrics']) == 3
        and len(crit['early_stopping_rules']) == 3
        and any('patient/lesion' in m for m in crit['open_set_and_ood_rejection_metrics'])
        and arch['model_nature'] == 'DEVELOPER_TRAINED_FIXED_WEIGHTS_ZERO_USER_TRAINING'
        and arch['input_contract']['channels'] == 2
        and arch['closed_set_classes'] == ['vestibular_schwannoma', 'meningioma', 'glioma']
        and len(arch['closed_set_classes']) == 3
        and arch['open_set_abstention_mechanism']['abstention_threshold']['max_softmax_prob_threshold'] == 0.70
        and '类型待确认' in arch['open_set_abstention_mechanism']['ui_behavior']['when_abstained_or_unconfident'],
        'C 患者级划分与分类可行性：跨来源强制去重门、三分类推荐闭集对齐（无转移瘤冒充）、患者/病灶级评价指标、双通道ROI分类头与开集拒识',
    )

    # 9. 旧落盘报告保持历史 v2；新函数输出 v3 不得覆写旧证据。
    json_path = _ROOT / 'Annotation_Projects' / 'goal-20261024' / 'P4-vs-seg-audit-01' / 'ood_precheck_and_p5_feasibility.json'
    check(
        json_path.is_file()
        and json.loads(json_path.read_text(encoding='utf-8'))['schema'] == 'mui-p5-ood-precheck-and-feasibility-v2'
        and OOD_FEASIBILITY_SCHEMA == 'mui-p5-ood-precheck-and-feasibility-v3',
        '历史 OOD v2 报告保留；当前入口改为 v3，不把旧报告冒充新证据',
    )

    # 10. R1 真实共享适配入口验证：坏输入真拒绝与非对称素数标记可逆性
    with tempfile.TemporaryDirectory() as bad_tmp_dir:
        import nibabel as nib
        bad_dir = Path(bad_tmp_dir)

        # 坏例 1: NaN 强度
        nan_file = bad_dir / "bad_nan.nii.gz"
        nan_data = np.zeros((10, 10, 10), dtype=np.float32)
        nan_data[5, 5, 5] = float('nan')
        nib.save(nib.Nifti1Image(nan_data, np.eye(4, dtype=np.float32)), str(nan_file))
        nan_rejected = False
        try:
            prepare_research_nifti_input(nan_file)
        except ResearchInputRejected as err:
            nan_rejected = True
            check('nonfinite_intensity' in err.failed_gates or 'NaN or Inf' in str(err), 'NaN 体素被真实入口明确拒绝')
        check(nan_rejected, 'prepare_research_nifti_input 实际拒绝非有限数值')

        # 坏例 2: 零方差退化图像
        zero_std_file = bad_dir / "bad_zero_std.nii.gz"
        nib.save(nib.Nifti1Image(np.zeros((10, 10, 10), dtype=np.float32), np.eye(4, dtype=np.float32)), str(zero_std_file))
        zero_std_rejected = False
        try:
            prepare_research_nifti_input(zero_std_file)
        except ResearchInputRejected as err:
            zero_std_rejected = True
            check('degenerate_intensity' in err.failed_gates or 'standard deviation' in str(err), '零方差退化图像被真实入口明确拒绝')
        check(zero_std_rejected, 'prepare_research_nifti_input 实际拒绝零方差图像')

        # 坏例 3: sform / qform 空间不一致
        mismatch_file = bad_dir / "bad_mismatch.nii.gz"
        bad_img = nib.Nifti1Image(np.ones((10, 10, 10), dtype=np.float32), np.eye(4, dtype=np.float32))
        bad_img.set_sform(np.eye(4, dtype=np.float32), code=1)
        bad_q = np.eye(4, dtype=np.float32)
        bad_q[0, 3] = 100.0  # 偏移 100 mm 制造严重空间几何冲突
        bad_img.set_qform(bad_q, code=1)
        nib.save(bad_img, str(mismatch_file))
        mismatch_rejected = False
        try:
            prepare_research_nifti_input(mismatch_file)
        except ResearchInputRejected as err:
            mismatch_rejected = True
            check('sform_qform_mismatch' in err.failed_gates or 'sform and qform' in str(err), 'sform/qform 空间严重不一致被真实入口明确拒绝')
        check(mismatch_rejected, 'prepare_research_nifti_input 实际拒绝 sform/qform 冲突图像')

        # 验证非对称素数标记 (3, 7, 11) 纯置换/翻转可逆性
        prime_verif = verify_synthetic_marker_round_trip((3, 7, 11), (2, 1, 0), (False, True, False), is_dicom_zyx=False)
        check(
            prime_verif['bit_identical_restoration'] is True
            and prime_verif['max_absolute_voxel_diff'] == 0,
            '非对称素数标记 (3, 7, 11) 空间置换与还原 100% bit-identical 验证通过',
        )

    # 11. R2 CLI 参数解析与 Dry-run / 准入防护真实性验证
    with tempfile.TemporaryDirectory() as cli_tmp_dir:
        cli_out = Path(cli_tmp_dir) / 'pkg_04a_cli_test'
        cmd_dry = [
            sys.executable,
            str(_ROOT / 'vs_seg_t1_p4_audit.py'),
            '--run-pkg-p4-04a-output-dir',
            str(cli_out),
            '--dry-run-pkg-p4-04a',
        ]
        res_dry = subprocess.run(cmd_dry, capture_output=True, text=True, cwd=str(_ROOT))
        check(res_dry.returncode == 0, 'vs_seg_t1_p4_audit.py --dry-run-pkg-p4-04a 退出码为 0')
        receipt_file = cli_out / 'dry_run_receipt.json'
        check(receipt_file.is_file(), 'dry_run_receipt.json 文件成功生成')
        receipt = json.loads(receipt_file.read_text(encoding='utf-8'))
        check(
            receipt['dry_run_verified'] is True
            and receipt['total_cases_verified'] == 7
            and len(receipt['cases']) == 7,
            'CLI Dry-run 成功验证 7 例候选用例无前向预处理与回执生成，无任何神经元前向计算',
        )

        # 验证未经授权的真实运行被 fail-closed 严格拦截
        cmd_unauth = [
            sys.executable,
            str(_ROOT / 'vs_seg_t1_p4_audit.py'),
            '--run-pkg-p4-04a-output-dir',
            str(cli_out),
        ]
        res_unauth = subprocess.run(cmd_unauth, capture_output=True, text=True, cwd=str(_ROOT))
        check(
            res_unauth.returncode != 0
            and 'not authorized' in res_unauth.stderr.lower(),
            'vs_seg_t1_p4_audit.py 未经授权的真实执行被严格 fail-closed 拦截并退出非零',
        )


class GoalP4VSSegAuditTests(unittest.TestCase):
    def test_01_p4_executable_audit_and_tamper_controls(self):
        test_p4_executable_audit_and_tamper_controls()

    def test_02_default_provider_real_vs_seg_202_ui_closed_loop(self):
        test_default_provider_real_vs_seg_202_ui_closed_loop()

    def test_03_supervisor_start_supersedes_active_job(self):
        test_supervisor_start_supersedes_active_job()

    def test_04_real_pkg_p4_00_vs_seg_203_ui_closed_loop(self):
        test_real_pkg_p4_00_vs_seg_203_ui_closed_loop()

    def test_05_real_pkg_p4_01_vs_seg_240_and_ledger_45_audit(self):
        test_real_pkg_p4_01_vs_seg_240_and_ledger_45_audit()

    def test_06_p5_readonly_audit_and_lesion_type_contracts(self):
        test_p5_readonly_audit_and_lesion_type_contracts()

    def test_07_p4_a_ood_precheck_and_p5_c_classification_feasibility(self):
        test_p4_a_ood_precheck_and_p5_c_classification_feasibility()


def main() -> int:
    _CHECKS.clear()
    test_p4_executable_audit_and_tamper_controls()
    test_default_provider_real_vs_seg_202_ui_closed_loop()
    test_supervisor_start_supersedes_active_job()
    test_real_pkg_p4_00_vs_seg_203_ui_closed_loop()
    test_real_pkg_p4_01_vs_seg_240_and_ledger_45_audit()
    test_p5_readonly_audit_and_lesion_type_contracts()
    test_p4_a_ood_precheck_and_p5_c_classification_feasibility()
    total, passed = len(_CHECKS), sum(_CHECKS)
    print(f'\nP4/P5 准入核查、45例留出账本与逐病灶类型识别只读方案验收汇总：{passed}/{total} 项通过')
    return 0 if passed == total else 1


if __name__ == '__main__':
    raise SystemExit(main())
