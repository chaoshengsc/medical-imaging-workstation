#!/usr/bin/env python3
"""P4 VS-Seg T1 可执行准入核查与默认候选载入全链路验收测试（不运行真实模型前向推理）。"""

from __future__ import annotations

import json
import os
import shutil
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
    P4AuditError,
    audit_vs_seg_p4_admission,
    load_nifti_zyx_uint8,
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
    check(
        gates['VS_SEG_CARD']['candidate_mask_admission']['admitted'] is True
        and gates['VS_SEG_CARD']['engineering_readiness_admission']['admitted'] is False
        and gates['VS_SEG_CARD']['execution_request_admission']['admitted'] is False
        and gates['VS_SEG_CARD']['product_execution_admission']['admitted'] is False
        and gates['VS_SEG_CARD']['lesion_type_admission']['admitted'] is False
        and gates['BIOMEDPARSE_CARD']['candidate_mask_admission']['admitted'] is False
        and on_disk['persisted_historical_model_prediction_arrays_count'] == 0
        and on_disk['has_loadable_historical_model_candidate_mask'] is False
        and on_disk['ui_candidate_entry_status'] == 'provider_identity_wired_awaiting_real_model_candidate_artifact'
        and on_disk['candidate_origin_semantics'] == 'self_declared_origin_tag_not_proof_of_model_execution'
        and len(report['bounded_verification_packages']) == 6
        and report['bounded_verification_packages'][0]['package_id'] == 'PKG-P4-00',
        'VS_SEG_CARD 通过待复核候选准入但保持执行/产品/瘤种门关闭，明确历史预测数组未落盘并附上 PKG-P4-00..PKG-P5-01 共 6 个有界包',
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


class GoalP4VSSegAuditTests(unittest.TestCase):
    def test_01_p4_executable_audit_and_tamper_controls(self):
        test_p4_executable_audit_and_tamper_controls()

    def test_02_default_provider_real_vs_seg_202_ui_closed_loop(self):
        test_default_provider_real_vs_seg_202_ui_closed_loop()

    def test_03_supervisor_start_supersedes_active_job(self):
        test_supervisor_start_supersedes_active_job()


def main() -> int:
    _CHECKS.clear()
    test_p4_executable_audit_and_tamper_controls()
    test_default_provider_real_vs_seg_202_ui_closed_loop()
    test_supervisor_start_supersedes_active_job()
    total, passed = len(_CHECKS), sum(_CHECKS)
    print(f'\nP4 准入核查与实际候选接线验收汇总：{passed}/{total} 项通过')
    return 0 if passed == total else 1


if __name__ == '__main__':
    raise SystemExit(main())
