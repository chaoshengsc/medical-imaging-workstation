#!/usr/bin/env python
# =============================================================================
# 目标模式 P3 验收测试：候选结果进入软件完整闭环 + 负向控制
#
# 覆盖范围（严格遵循授权边界：零真实肿瘤模型前向推理、零新下载、零训练）：
#   1. 三类结果身份（study_signal / lesion_candidate_mask / lesion_type_prediction）
#      严格分离与准入闸门：
#      - 仓库内 VS_SEG_CARD 与 BIOMEDPARSE_CARD 在 candidate_mask_admission、
#        product_execution_admission、lesion_type_admission 下仍全部 fail-closed。
#      - 通过 candidate_mask_admission 绝不降低 product_execution_admission 或
#        lesion_type_admission。
#      - study_signal、prompt 名称、分割目标名称（如 vestibular schwannoma）
#        严禁冒充候选 mask 的瘤种或进入 qualify_lesion_type_prediction。
#   2. 来源/几何/模型/预处理全绑定与负向拒绝：
#      - 拒绝原始 .nii/.nii.gz 路径、符号链接、超限文件（读盘前拦截）、
#        仅凭 case_id/patient_id + shape 匹配的无绑定 .npz。
#      - 拒绝 SourceBinding、geometry_binding、affine_lps、model_id、model_version、
#        weights_sha256、request_digest、dicom_rescale_digest、preprocess_digest、
#        postprocess_digest、mask_sha256 任一失配。
#      - 工程包保存（_validate_layer_metadata）拒绝可写、自动采用或宣称瘤种的候选图层。
#   3. Qt 异步生命周期与竞态负向控制（使用受监督独立子进程 fake worker）：
#      - 运行中取消、切换序列、切换病例/检查、关闭窗口、以及过期的晚到回调，
#        均不得污染当前或新序列状态。
#   4. 合成斜位 MRI + 两例恢复真实 MRI（VS-SEG-002、VS-SEG-003）端到端产品闭环：
#      - 后台子进程候选产出 → 只读 AI 候选图层接入（默认不自动采用、type_status=unknown）
#      - Qt 只读复核 → 显式点击“采用”进入病灶工作层 → 三平面单体素画笔/橡皮精修
#      - 真实 3D 表面弹窗（拖拽旋转、视角切换、STL 导出、零 mask 篡改）
#      - 撤销精修与撤销采用（原只读候选保持不可变） → 重新采用与精修
#      - 保存 .miwproj + 导出独立工作层 .npz + 导出受控候选 .npz → 普通启动自动恢复与重读校验
# =============================================================================

from __future__ import annotations

import csv
import io
import json
import os
import sys
import tempfile
import time
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
_TESTS_DIR = os.path.join(_ROOT, 'tests')
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import numpy as np
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage, generate_uid
from PySide6.QtCore import QEventLoop, QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QPushButton
from test_vs_seg_t1_adapter import _orientations
from test_vs_seg_t1_adapter import _series as _make_synthetic_mr_series

from annotation_lab import MeshView
from constants import TOOL_SEG_BRUSH, TOOL_SEG_ERASE
from main import MedicalViewer
from project_store import ProjectError, capture_project_snapshot, load_working_mask_npz
from study_data import StudyDocument
from tumor_model_admission import (
    BIOMEDPARSE_CARD,
    KCL_VS_SEG_T1_MODEL_ID,
    KCL_VS_SEG_T1_TASK_VARIANT,
    OFFICIAL_VS_T1_MODEL_SPACE,
    RESULT_IDENTITY_LESION_CANDIDATE_MASK,
    RESULT_IDENTITY_LESION_TYPE_PREDICTION,
    RESULT_IDENTITY_STUDY_SIGNAL,
    VS_SEG_CARD,
    CandidateAdmissionError,
    ModelAdmissionCard,
    MRISequenceEvidence,
    SequenceEvidenceState,
    VST1Request,
    admit_vs_t1_execution,
    candidate_mask_admission,
    lesion_type_admission,
    product_execution_admission,
    qualify_bound_candidate_mask,
    qualify_lesion_type_prediction,
    qualify_vs_t1_source,
)
from vs_seg_t1_adapter import prepare_vs_t1_image, restore_vs_t1_mask
from vs_seg_t1_supervisor import VSWorkerSupervisor
from vs_seg_t1_worker import (
    load_bound_candidate_npz,
    save_bound_candidate_npz,
)

_CASES_DIR = os.path.join(_ROOT, 'Annotation_Projects', 'recovered_vestibular_schwannoma_cases')
_MANIFEST = os.path.join(_CASES_DIR, 'manifest.json')

_CHECKS: list[bool] = []


def check(cond: bool, label: str) -> None:
    _CHECKS.append(bool(cond))
    print(('  PASS ' if cond else '  FAIL ') + label)
    if not cond:
        raise AssertionError(label)


def _admitted_test_vs_card() -> ModelAdmissionCard:
    """返回真实 VS_SEG_CARD（仅通过 candidate_mask_admission，不获批产品自动执行或瘤种输出）。"""
    return VS_SEG_CARD


def _build_vs_request(series) -> VST1Request:
    from tumor_model_admission import build_confirmed_vs_t1_request

    manifest_req = build_confirmed_vs_t1_request(series)
    if manifest_req is not None:
        return manifest_req
    qualified = qualify_vs_t1_source(series)
    assert qualified.qualified and qualified.source_binding is not None
    evidence = MRISequenceEvidence(
        state=SequenceEvidenceState.CONFIRMED,
        sequence='contrast-enhanced-t1-weighted',
        basis='human-reviewed-record',
        record_digest='a' * 64,
        source_binding=qualified.source_binding,
    )
    return VST1Request(
        task_variant=KCL_VS_SEG_T1_TASK_VARIANT,
        model_id=KCL_VS_SEG_T1_MODEL_ID,
        source_binding=qualified.source_binding,
        sequence_evidence=evidence,
        model_space=OFFICIAL_VS_T1_MODEL_SPACE,
    )


def _attest(restored, request=None) -> dict:
    """模拟真实 worker 回显的身份：回显值取自固定常量（与已签发请求一致），而非由准入函数补默认值。"""
    from tumor_model_admission import (
        KCL_VS_SEG_T1_POSTPROCESS_DIGEST,
        KCL_VS_SEG_T1_PREPROCESS_DIGEST,
        KCL_VS_SEG_T1_TASK_VARIANT,
        KCL_VS_SEG_T1_WEIGHT_DIGEST,
    )
    return {
        'candidate_origin': 'attested_vs_t1_worker',
        'mask_zyx': restored.mask_zyx,
        'source_binding': restored.source_binding,
        'affine_lps': restored.affine_lps,
        'request_digest': restored.request_digest,
        'dicom_rescale_digest': restored.dicom_rescale_digest,
        'model_id': restored.model_id,
        'model_version': restored.model_version,
        'source_shape_zyx': restored.source_shape_zyx,
        'weights_sha256': KCL_VS_SEG_T1_WEIGHT_DIGEST,
        'task_variant': request.task_variant if request is not None else KCL_VS_SEG_T1_TASK_VARIANT,
        'preprocess_digest': KCL_VS_SEG_T1_PREPROCESS_DIGEST,
        'postprocess_digest': KCL_VS_SEG_T1_POSTPROCESS_DIGEST,
    }


def _source_mask_to_model(source_mask_zyx: np.ndarray, prepared) -> np.ndarray:
    mask = source_mask_zyx.transpose(2, 1, 0)
    mask = np.transpose(mask, prepared.model_axis_to_source_axis)
    for axis, flip in enumerate(prepared.model_axis_flips):
        if flip:
            mask = np.flip(mask, axis=axis)
    return np.ascontiguousarray(mask, dtype=np.uint8)


def _write_fake_worker_script(script_path: Path, *, sleep_seconds: float = 0.0) -> None:
    """生成隔离的子进程 fake worker 脚本：校验 staged job 并写出模型空间二值 mask（零模型推理）。"""
    script_path.write_text(
        f"""#!/usr/bin/env python
import argparse
import os
import sys
import time
import numpy as np

sys.path.insert(0, {repr(_ROOT)})
from vs_seg_t1_worker import load_staged_worker_input, write_worker_candidate

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--job-dir', required=True)
    parser.add_argument('--kcl-source', required=True)
    parser.add_argument('--weights', required=True)
    args = parser.parse_args()
    if {float(sleep_seconds)!r} > 0:
        time.sleep({float(sleep_seconds)!r})
    request, image = load_staged_worker_input(args.job_dir)
    shape_xyz = tuple(int(v) for v in image.shape[1:])
    expected_path = os.path.join(os.path.dirname(os.path.abspath(args.job_dir)), 'expected_model_mask.npy')
    if os.path.isfile(expected_path):
        mask_xyz = np.load(expected_path, allow_pickle=False)
    else:
        mask_xyz = np.zeros(shape_xyz, dtype=np.uint8)
        cx, cy, cz = shape_xyz[0] // 2, shape_xyz[1] // 2, shape_xyz[2] // 2
        rx = max(2, min(6, shape_xyz[0] // 4))
        ry = max(2, min(6, shape_xyz[1] // 4))
        rz = max(1, min(3, shape_xyz[2] // 3))
        mask_xyz[max(0, cx - rx):min(shape_xyz[0], cx + rx),
                 max(0, cy - ry):min(shape_xyz[1], cy + ry),
                 max(0, cz - rz):min(shape_xyz[2], cz + rz)] = 1
    write_worker_candidate(args.job_dir, request, mask_xyz)

if __name__ == '__main__':
    main()
""",
        encoding='utf-8',
    )


def _make_test_supervisor(root: Path, worker_script: Path, *, timeout_seconds: float = 10.0) -> VSWorkerSupervisor:
    kcl_dir = root / 'kcl-source'
    kcl_dir.mkdir(parents=True, exist_ok=True)
    weights_path = root / 'weights.zip'
    if not weights_path.exists():
        weights_path.write_bytes(b'synthetic-weights-placeholder')
    return VSWorkerSupervisor(
        python_executable=Path(sys.executable),
        worker_script=worker_script,
        kcl_source=kcl_dir,
        weights_path=weights_path,
        max_rss_bytes=512 * 1024 * 1024,
        rss_poll_interval_seconds=0.05,
        timeout_seconds=timeout_seconds,
        terminate_grace_seconds=0.1,
    )


def _write_synthetic_mr_dicom_dir(
    target_dir: Path,
    *,
    study_uid: str | None = None,
    series_uid: str | None = None,
    shape: tuple[int, int, int] = (10, 20, 22),
    directions: np.ndarray | None = None,
) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    study_uid = study_uid or generate_uid()
    series_uid = series_uid or generate_uid()
    if directions is None:
        directions = np.eye(3)
    normal = np.cross(directions[:, 0], directions[:, 1])
    origin = np.array((24.0, -16.0, 5.0))
    z_count, rows, cols = shape
    for z in range(z_count):
        sop_uid = generate_uid()
        meta = FileMetaDataset()
        meta.MediaStorageSOPClassUID = MRImageStorage
        meta.MediaStorageSOPInstanceUID = sop_uid
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
        fp = target_dir / f'{series_uid[-6:]}_{z:03d}.dcm'
        ds = FileDataset(str(fp), {}, file_meta=meta, preamble=b'\0' * 128)
        ds.PatientID = f'SYNTH_P3_{series_uid[-4:]}'
        ds.PatientName = f'SYNTH^P3^{series_uid[-4:]}'
        ds.StudyInstanceUID = study_uid
        ds.SeriesInstanceUID = series_uid
        ds.SOPInstanceUID = sop_uid
        ds.SOPClassUID = MRImageStorage
        ds.Modality = 'MR'
        ds.SeriesDescription = f'T1_CE_{series_uid[-4:]}'
        ds.InstanceNumber = z + 1
        ds.ImageOrientationPatient = [float(v) for v in (*directions[:, 0], *directions[:, 1])]
        ds.ImagePositionPatient = [float(v) for v in (origin + normal * z * 1.5)]
        ds.PixelSpacing = [0.9, 0.8]
        ds.SliceThickness = 1.5
        ds.SamplesPerPixel = 1
        ds.PhotometricInterpretation = 'MONOCHROME2'
        ds.Rows = rows
        ds.Columns = cols
        ds.BitsAllocated = 16
        ds.BitsStored = 16
        ds.HighBit = 15
        ds.PixelRepresentation = 1
        arr = (np.arange(rows * cols, dtype=np.int16).reshape(rows, cols) + z * 25)
        ds.PixelData = arr.tobytes()
        ds.save_as(str(fp), write_like_original=False)
    return target_dir


def test_result_identities_and_admission_gates() -> None:
    print('\n[1. 三类结果身份严格分离与准入闸门核查]')
    bm_cand = candidate_mask_admission(BIOMEDPARSE_CARD)
    bm_prod = product_execution_admission(BIOMEDPARSE_CARD)
    bm_type = lesion_type_admission(BIOMEDPARSE_CARD)
    check(
        not bm_cand.admitted and not bm_prod.admitted and not bm_type.admitted,
        f'{BIOMEDPARSE_CARD.model_id} 在候选/产品执行/逐病灶类型三道闸门下均保持拒绝',
    )
    vs_cand = candidate_mask_admission(VS_SEG_CARD)
    vs_prod = product_execution_admission(VS_SEG_CARD)
    vs_type = lesion_type_admission(VS_SEG_CARD)
    check(
        vs_cand.admitted and not vs_prod.admitted and not vs_type.admitted,
        f'{VS_SEG_CARD.model_id} 通过待人工复核候选准入（candidate_mask_admission），但产品执行与逐病灶类型闸门保持拒绝',
    )

    series = _make_synthetic_mr_series(_orientations()['oblique'])
    req = _build_vs_request(series)
    exec_dec = admit_vs_t1_execution(req, series)
    check(
        not exec_dec.admitted and 'engineering_runtime_not_ready' in exec_dec.failed_gates,
        'admit_vs_t1_execution 保持关闭（engineering_runtime_not_ready）',
    )

    test_card = _admitted_test_vs_card()
    check(
        test_card is VS_SEG_CARD and candidate_mask_admission(test_card).admitted,
        '真实 VS_SEG_CARD 通过 candidate_mask_admission（无需伪造测试准入卡）',
    )
    check(
        not product_execution_admission(test_card).admitted
        and not lesion_type_admission(test_card).admitted,
        '通过 candidate_mask_admission 绝不放行 product_execution_admission 或 lesion_type_admission',
    )

    prepared = prepare_vs_t1_image(req, series)
    src_mask = np.zeros(series.volume.shape, dtype=np.uint8)
    src_mask[1:4, 2:6, 3:7] = 1
    restored = restore_vs_t1_mask(_source_mask_to_model(src_mask, prepared), prepared, series)

    bound = qualify_bound_candidate_mask(test_card, _attest(restored, req), series, request=req, prepared=prepared)
    check(
        bound.result_identity == RESULT_IDENTITY_LESION_CANDIDATE_MASK
        and bound.type_status == 'unknown'
        and bound.type_scope == 'no-prediction'
        and bound.type_prediction is None
        and bound.provenance['requires_review'] is True
        and bound.provenance['auto_adopted'] is False,
        '合规候选产物绑定 lesion_candidate_mask 身份、requires_review=True、auto_adopted=False、type_status=unknown',
    )

    # 负向：study_signal 冒充 candidate_mask
    base_dict = _attest(restored, req)
    try:
        qualify_bound_candidate_mask(
            test_card,
            {**base_dict, 'result_identity': RESULT_IDENTITY_STUDY_SIGNAL},
            series,
            request=req,
            prepared=prepared,
        )
        raised = False
    except CandidateAdmissionError as exc:
        raised = 'study_signal_not_a_mask' in exc.failed_gates
    check(raised, '拒绝将 study_signal 当作 lesion_candidate_mask 接入')

    # 负向：携带 prompt_name / target_name / study_signal / 专用分割器目标名称作为瘤种
    for bad_field, bad_val in (
        ('tumor_type', 'vestibular schwannoma'),
        ('target_name', 'vestibular schwannoma'),
        ('segmentation_target_name', 'meningioma'),
        ('prompt_name', 'vestibular schwannoma on T1+C'),
        ('study_signal', {'top_class': 'schwannoma', 'score': 0.99}),
        ('type_prediction', 'vestibular schwannoma'),
        ('type_status', 'predicted'),
    ):
        try:
            qualify_bound_candidate_mask(
                test_card,
                {**base_dict, bad_field: bad_val},
                series,
                request=req,
                prepared=prepared,
            )
            rejected = False
        except CandidateAdmissionError as exc:
            rejected = 'unadmitted_type_claim' in exc.failed_gates
        check(rejected, f'候选准入拒绝夹带未获批瘤种/信号声明 ({bad_field})')

    # 负向：身份依据缺失时不得用默认值补成“已验证”
    for missing in ('weights_sha256', 'task_variant', 'preprocess_digest',
                    'postprocess_digest', 'request_digest', 'model_version'):
        partial = {k: v for k, v in base_dict.items() if k != missing}
        try:
            qualify_bound_candidate_mask(test_card, partial, series, request=req, prepared=prepared)
            hit = False
        except CandidateAdmissionError as exc:
            hit = missing in exc.failed_gates
        check(hit, f'缺少 {missing} 时拒绝接入，不以默认值补全')
    try:
        qualify_bound_candidate_mask(test_card, base_dict, series)
        hit = False
    except CandidateAdmissionError as exc:
        hit = 'request_identity_missing' in exc.failed_gates
    check(hit, '既无请求也无预处理身份依据时拒绝接入 (request_identity_missing)')

    # 负向：qualify_lesion_type_prediction 拒绝候选卡与禁止的来源
    for bad_source_kind in ('study_signal', 'study_level_max_score', 'prompt_name', 'segmentation_target_name'):
        type_decision = qualify_lesion_type_prediction(
            test_card,
            {
                'result_identity': RESULT_IDENTITY_LESION_TYPE_PREDICTION,
                'source_kind': bad_source_kind,
                'lesion_id': 'lesion-001',
                'result_version': 'ai-1',
                'mask_sha256': bound.mask_sha256,
                'source_binding': bound.source_binding,
                'type_prediction': 'vestibular schwannoma',
            },
            series=series,
        )
        check(
            not type_decision.admitted
            and 'prohibited_type_source' in type_decision.failed_gates
            and 'product_execution' in type_decision.failed_gates,
            f'qualify_lesion_type_prediction 拒绝由 {bad_source_kind} 派生的伪病灶类型及未过准入的模型卡',
        )


def test_source_binding_and_artifact_negative_controls() -> None:
    print('\n[2. 来源/几何/模型/预处理全绑定与产物负向控制]')
    series_a = _make_synthetic_mr_series(_orientations()['oblique'])
    series_b = _make_synthetic_mr_series(_orientations()['axial_lps'])
    req_a = _build_vs_request(series_a)
    prepared_a = prepare_vs_t1_image(req_a, series_a)
    test_card = _admitted_test_vs_card()

    src_mask = np.zeros(series_a.volume.shape, dtype=np.uint8)
    src_mask[1:3, 2:5, 2:6] = 1
    restored_a = restore_vs_t1_mask(_source_mask_to_model(src_mask, prepared_a), prepared_a, series_a)
    bound_a = qualify_bound_candidate_mask(test_card, _attest(restored_a, req_a), series_a, request=req_a, prepared=prepared_a)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # 2.1 拒绝原始 NIfTI 路径
        nifti_path = root / 'VS-SEG-002_seg.nii.gz'
        nifti_path.write_bytes(b'fake-nifti-bytes')
        for fn in (
            lambda: qualify_bound_candidate_mask(test_card, str(nifti_path), series_a, request=req_a),
            lambda: load_bound_candidate_npz(nifti_path, test_card, series_a, request=req_a),
        ):
            try:
                fn()
                rejected = False
            except CandidateAdmissionError as exc:
                rejected = 'unbound_nifti_or_shape_only' in exc.failed_gates
            check(rejected, '拒绝直接载入无来源绑定的 .nii.gz 路径')

        # 2.2 拒绝仅按 case_id/patient_id + shape 匹配的无绑定 NPZ 或字典
        unbound_npz = root / 'unbound_shape_only.npz'
        np.savez_compressed(unbound_npz, mask=src_mask, case_id=np.array('VS-SEG-002'))
        try:
            load_bound_candidate_npz(unbound_npz, test_card, series_a, request=req_a)
            rejected_npz = False
        except CandidateAdmissionError as exc:
            rejected_npz = 'unbound_nifti_or_shape_only' in exc.failed_gates
        check(rejected_npz, '拒绝仅包含 mask + case_id/shape 的无绑定 NPZ 产物')

        try:
            qualify_bound_candidate_mask(
                test_card,
                {'case_id': 'VS-SEG-002', 'patient_id': 'VS-SEG-002', 'mask_zyx': src_mask},
                series_a,
                request=req_a,
            )
            rejected_dict = False
        except CandidateAdmissionError as exc:
            rejected_dict = (
                'unbound_nifti_or_shape_only' in exc.failed_gates
                and 'source_binding' in exc.failed_gates
            )
        check(rejected_dict, '拒绝仅按病例名与数组形状匹配的字典候选')

        # 2.3 受控候选 NPZ 保存与跨序列/篡改拒绝
        good_npz = save_bound_candidate_npz(root / 'bound_candidate.npz', bound_a)
        reloaded = load_bound_candidate_npz(good_npz, test_card, series_a, request=req_a, prepared=prepared_a)
        check(
            np.array_equal(reloaded.mask_zyx, src_mask)
            and reloaded.mask_sha256 == bound_a.mask_sha256
            and reloaded.source_binding == bound_a.source_binding,
            '受控候选 NPZ 往返校验通过且保持逐体素与 SHA-256 一致',
        )

        # 把序列 A 的受控候选套到同形状的序列 B 上必须被拒绝
        try:
            load_bound_candidate_npz(good_npz, test_card, series_b)
            cross_rejected = False
        except CandidateAdmissionError as exc:
            cross_rejected = 'source_binding' in exc.failed_gates
        check(cross_rejected, '拒绝将序列 A 的受控候选 NPZ 套用到同形状的另一序列 B')

        # 预读文件大小门（不读取整包即拦截）
        try:
            load_bound_candidate_npz(good_npz, test_card, series_a, max_archive_bytes=64)
            size_rejected = False
        except CandidateAdmissionError as exc:
            size_rejected = 'candidate_artifact_size' in exc.failed_gates
        check(size_rejected, '受控候选 NPZ 在读盘前拦截超限文件 (candidate_artifact_size)')

        # 篡改模型版本 / 权重哈希 / 预处理摘要 / DICOM rescale 摘要
        for field, bad_value, expected_gate in (
            ('model_version', '0' * 40, 'model_version'),
            ('weights_sha256', 'f' * 64, 'weights_sha256'),
            ('request_digest', 'e' * 64, 'request_digest'),
            ('dicom_rescale_digest', 'd' * 64, 'dicom_rescale_digest'),
            ('preprocess_digest', 'c' * 64, 'preprocess_digest'),
            ('postprocess_digest', 'b' * 64, 'postprocess_digest'),
        ):
            tampered = replace(bound_a, **{field: bad_value})
            try:
                qualify_bound_candidate_mask(test_card, tampered, series_a, request=req_a, prepared=prepared_a)
                gate_hit = False
            except CandidateAdmissionError as exc:
                gate_hit = expected_gate in exc.failed_gates
            check(gate_hit, f'候选准入拦截被篡改的 {field} ({expected_gate})')

        # 2.4 工程包持久化拒绝违反只读或未知瘤种契约的候选图层
        doc = StudyDocument(series_a.study_uid)
        doc.attach_sources([series_a])
        sid = series_a.series_uid
        version, _ = doc.ingest_candidate_mask(sid, test_card, bound_a, request=req_a, prepared=prepared_a)
        doc.series[sid].layers[version].provenance['type_prediction'] = 'vestibular schwannoma'
        try:
            capture_project_snapshot(doc)
            snapshot_rejected = False
        except ProjectError:
            snapshot_rejected = True
        check(snapshot_rejected, 'capture_project_snapshot 拒绝被注入 type_prediction 的候选图层')


def test_qt_async_worker_lifecycle_and_race_controls() -> None:
    print('\n[3. Qt 异步候选子进程生命周期：取消、切序列、切病例、关窗与过期回调拦截]')
    QApplication.instance() or QApplication(sys.argv[:1])
    test_card = _admitted_test_vs_card()

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env_patch = {'MUI_PROJECT_SETTINGS_INI': str(root / 'settings.ini')}
        shared_study_uid = generate_uid()
        _write_synthetic_mr_dicom_dir(
            root / 'study1',
            study_uid=shared_study_uid,
            series_uid=generate_uid(),
            directions=_orientations()['axial_lps'],
        )
        _write_synthetic_mr_dicom_dir(
            root / 'study1',
            study_uid=shared_study_uid,
            series_uid=generate_uid(),
            directions=_orientations()['oblique'],
        )
        study2_dir = _write_synthetic_mr_dicom_dir(
            root / 'study2',
            study_uid=generate_uid(),
            series_uid=generate_uid(),
            directions=_orientations()['axial_lps'],
        )

        slow_script = root / 'slow_worker.py'
        _write_fake_worker_script(slow_script, sleep_seconds=1.5)

        with patch.dict(os.environ, env_patch):
            viewer = MedicalViewer(
                data_dir=str(root / 'study1'),
                project_dir=str(root / 'projects'),
                autosave=False,
                restore_recent=False,
            )
            viewer.show()
            QApplication.processEvents()

            # 3.1 拒绝未过 candidate_mask_admission 的真实卡片（BIOMEDPARSE_CARD）启动 worker
            sup_idle = _make_test_supervisor(root / 'sup0', slow_script)
            try:
                active_src = viewer.study_document.series[viewer.active_series_uid].source
                req_active = _build_vs_request(active_src)
                started_unadmitted = viewer.start_candidate_mask_worker(
                    BIOMEDPARSE_CARD, req_active, supervisor=sup_idle
                )
                check(
                    not started_unadmitted and 'task_compatibility' in viewer._last_candidate_error,
                    'start_candidate_mask_worker 拒绝未通过 candidate_mask_admission 的真实 BIOMEDPARSE_CARD',
                )
            finally:
                sup_idle.shutdown(wait=True)

            # 3.1b 候选载入许可不等于模型运行许可：默认入口仍须单独通过执行准入
            sup_exec = _make_test_supervisor(root / 'sup_exec', slow_script)
            try:
                active_src = viewer.study_document.series[viewer.active_series_uid].source
                req_active = _build_vs_request(active_src)
                started_default = viewer.start_candidate_mask_worker(
                    test_card, req_active, supervisor=sup_exec
                )
                check(
                    not started_default and viewer._candidate_worker is None
                    and 'engineering_runtime_not_ready' in viewer._last_candidate_error
                    and candidate_mask_admission(test_card).admitted,
                    '候选准入通过但执行准入未过时，默认运行入口拒绝启动 (engineering_runtime_not_ready)',
                )
            finally:
                sup_exec.shutdown(wait=True)

            # 3.2 运行中显式取消
            sup_cancel = _make_test_supervisor(root / 'sup1', slow_script)
            try:
                active_src = viewer.study_document.series[viewer.active_series_uid].source
                req_active = _build_vs_request(active_src)
                started = viewer.start_candidate_mask_worker(
                    test_card, req_active, supervisor=sup_cancel, protocol_test_only=True
                )
                check(started and viewer._candidate_worker is not None, '后台候选子进程任务成功启动')
                viewer.cancel_candidate_mask_worker(wait=True)
                QApplication.processEvents()
                rec = viewer.study_document.series[viewer.active_series_uid]
                check(
                    set(rec.layers) == {'working-organs', 'working-manual'}
                    and not rec.working_mask.any(),
                    '运行中取消候选任务后不产生任何只读图层或工作层污染',
                )
            finally:
                sup_cancel.shutdown(wait=True)

            # 3.3 运行中切换同一检查下的另一序列
            sup_switch_series = _make_test_supervisor(root / 'sup2', slow_script)
            try:
                first_uid = viewer.active_series_uid
                other_uid = next(uid for uid in viewer.study_document.series if uid != first_uid)
                active_src = viewer.study_document.series[first_uid].source
                req_first = _build_vs_request(active_src)
                worker_ref = None
                started = viewer.start_candidate_mask_worker(
                    test_card, req_first, supervisor=sup_switch_series, protocol_test_only=True
                )
                worker_ref = viewer._candidate_worker
                check(started and worker_ref is not None, '在序列 1 上启动候选任务')
                viewer._activate_series(other_uid)
                if worker_ref.isRunning():
                    loop = QEventLoop()
                    worker_ref.finished.connect(loop.quit)
                    loop.exec()
                QApplication.processEvents()
                check(
                    viewer.active_series_uid == other_uid
                    and set(viewer.study_document.series[first_uid].layers) == {'working-organs', 'working-manual'}
                    and set(viewer.study_document.series[other_uid].layers) == {'working-organs', 'working-manual'},
                    '运行中切换序列自动取消并作废旧候选任务，新旧序列均无串扰',
                )
            finally:
                sup_switch_series.shutdown(wait=True)

            # 3.4 运行中切换到新检查/新病例（load_data）及模拟过期回调
            sup_switch_study = _make_test_supervisor(root / 'sup3', slow_script)
            try:
                cur_src = viewer.study_document.series[viewer.active_series_uid].source
                req_cur = _build_vs_request(cur_src)
                started = viewer.start_candidate_mask_worker(
                    test_card, req_cur, supervisor=sup_switch_study, protocol_test_only=True
                )
                old_worker = viewer._candidate_worker
                check(started and old_worker is not None, '切换病例前候选任务已启动')
                viewer.load_data(str(study2_dir))
                QApplication.processEvents()
                new_uid = viewer.active_series_uid
                # 即使伪造一个携带 bound_candidate 的旧代次 worker 回调，也必须被静默丢弃
                from annotation_lab import CandidateMaskWorker
                prep_old = prepare_vs_t1_image(req_cur, cur_src)
                fake_mask = np.zeros(cur_src.volume.shape, dtype=np.uint8)
                fake_mask[0, 0, 0] = 1
                restored_old = restore_vs_t1_mask(
                    _source_mask_to_model(fake_mask, prep_old), prep_old, cur_src
                )
                stale_worker = CandidateMaskWorker(
                    test_card,
                    req_cur,
                    cur_src,
                    viewer.study_document.document_id,
                    new_uid,
                    cur_src.source_binding,
                    cur_src.geometry_binding,
                    viewer._candidate_generation - 1,
                    supervisor=sup_switch_study,
                    parent=viewer,
                )
                stale_worker.bound_candidate = qualify_bound_candidate_mask(
                    test_card, _attest(restored_old, req_cur), cur_src, request=req_cur, prepared=prep_old
                )
                with patch.object(viewer, 'sender', return_value=stale_worker):
                    viewer._on_candidate_worker_finished()
                QApplication.processEvents()
                check(
                    set(viewer.study_document.series[new_uid].layers) == {'working-organs', 'working-manual'}
                    and not viewer.study_document.series[new_uid].working_mask.any(),
                    '切换病例及过期晚到回调被严格拦截，零状态污染',
                )
            finally:
                sup_switch_study.shutdown(wait=True)

            # 3.4 取消只作用于自己的 handle：未启动的同伴任务取消不得误伤共享监督器中的在途任务
            from annotation_lab import CandidateMaskWorker
            sup_shared = _make_test_supervisor(root / 'sup_shared', slow_script)
            try:
                cur_src = viewer.study_document.series[viewer.active_series_uid].source
                req_cur = _build_vs_request(cur_src)
                started = viewer.start_candidate_mask_worker(test_card, req_cur, supervisor=sup_shared, protocol_test_only=True)
                running = viewer._candidate_worker
                deadline = time.monotonic() + 8.0
                while running is not None and running._handle is None and time.monotonic() < deadline:
                    QApplication.processEvents()
                    time.sleep(0.02)
                bystander = CandidateMaskWorker(
                    test_card, req_cur, cur_src, viewer.study_document.document_id,
                    viewer.active_series_uid, cur_src.source_binding, cur_src.geometry_binding,
                    viewer._candidate_generation, supervisor=sup_shared, parent=viewer,
                )
                bystander.cancel()
                check(
                    started and running is not None and running._handle is not None
                    and not running.cancelled.is_set()
                    and not running._handle._cancel_event.is_set()
                    and bystander.cancelled.is_set(),
                    '取消另一个任务只取消其自身 handle，共享监督器中的在途任务不受影响',
                )
                viewer.cancel_candidate_mask_worker(wait=True)
                QApplication.processEvents()
                check(
                    running._handle._cancel_event.is_set(),
                    '在途任务经自身取消入口仍可被取消',
                )
            finally:
                sup_shared.shutdown(wait=True)

            # 3.45 界面入口：缺身份依据时拒绝；提供已准入模型卡与请求时只读接入
            check(
                hasattr(viewer, 'btn_load_candidate') and not viewer.btn_load_candidate.isEnabled()
                and ('序列证据' in viewer.btn_load_candidate.toolTip()
                     or 'sequence evidence' in viewer.btn_load_candidate.toolTip()),
                '默认 provider 拒绝未确认序列时，候选按钮禁用并说明证据缺失',
            )
            layers_before = set(viewer.study_document.series[viewer.active_series_uid].layers)
            with patch.object(QMessageBox, 'warning', return_value=QMessageBox.Ok) as warn:
                refused = not viewer.load_candidate_mask_from_dialog()
            check(
                refused and warn.called
                and set(viewer.study_document.series[viewer.active_series_uid].layers) == layers_before,
                '未配置模型卡与请求身份时界面入口明确拒绝且不新增图层',
            )
            ui_src = viewer.study_document.series[viewer.active_series_uid].source
            ui_req = _build_vs_request(ui_src)
            ui_prepared = prepare_vs_t1_image(ui_req, ui_src)
            ui_mask = np.zeros(ui_src.volume.shape, dtype=np.uint8)
            ui_mask[1:4, 2:6, 3:7] = 1
            ui_restored = restore_vs_t1_mask(_source_mask_to_model(ui_mask, ui_prepared), ui_prepared, ui_src)
            ui_bound = qualify_bound_candidate_mask(
                test_card, _attest(ui_restored, ui_req), ui_src, request=ui_req, prepared=ui_prepared)
            ui_npz = root / 'ui_candidate.npz'
            save_bound_candidate_npz(ui_npz, ui_bound)
            provider_calls = []
            provider_state = {'identity': (test_card, ui_req)}
            def ui_provider(source):
                provider_calls.append(source)
                return provider_state['identity']
            viewer.candidate_identity_provider = ui_provider
            check(viewer.btn_load_candidate.isEnabled() and len(provider_calls) == 1,
                  '切换到合格 provider 后按钮立即启用')
            for _ in range(3):
                viewer._refresh_mask_io_controls()
            check(len(provider_calls) == 1,
                  '同一 provider、来源和绑定反复刷新只查询一次 UI 可用性')
            provider_state['identity'] = None
            with patch.object(QMessageBox, 'warning', return_value=QMessageBox.Ok) as warn:
                refused_on_click = not viewer.load_candidate_mask_from_dialog(str(ui_npz))
            check(refused_on_click and warn.called and not viewer.btn_load_candidate.isEnabled()
                  and set(viewer.study_document.series[viewer.active_series_uid].layers) == layers_before,
                  '按钮曾可用时点击仍重新查询 provider；身份撤销后拒绝并更新禁用状态')
            viewer.candidate_identity_provider = lambda source: (test_card, ui_req)
            check(viewer.btn_load_candidate.isEnabled(), 'provider 切换后按钮重新检查并启用')
            ui_record = viewer.study_document.series[viewer.active_series_uid]
            original_binding = ui_record.source_binding
            ui_record.source_binding = None
            viewer._refresh_mask_io_controls()
            check(not viewer.btn_load_candidate.isEnabled(), '来源绑定失效后按钮立即禁用')
            ui_record.source_binding = original_binding
            viewer._refresh_mask_io_controls()
            check(viewer.btn_load_candidate.isEnabled(), '恢复来源绑定后重新查询并启用')
            viewer.candidate_identity_provider = lambda source: (_ for _ in ()).throw(RuntimeError('provider failed'))
            check(not viewer.btn_load_candidate.isEnabled() and '检查失败' in viewer.btn_load_candidate.toolTip(),
                  'provider 异常转为禁用提示，不让 UI 刷新崩溃')
            viewer.candidate_identity_provider = lambda source: (test_card, ui_req)
            with patch('annotation_lab.QFileDialog.getOpenFileName', return_value=(str(ui_npz), '')):
                viewer.btn_load_candidate.click()
            ok = len(set(viewer.study_document.series[viewer.active_series_uid].layers) - layers_before) == 1
            new_layers = set(viewer.study_document.series[viewer.active_series_uid].layers) - layers_before
            check(
                ok and len(new_layers) == 1
                and viewer.study_document.series[viewer.active_series_uid].layers[next(iter(new_layers))].readonly,
                '提供模型卡与请求身份后，界面入口把候选载入为只读图层',
            )
            viewer.candidate_identity_provider = None
            check(not viewer.btn_load_candidate.isEnabled()
                  and ('未配置' in viewer.btn_load_candidate.toolTip()
                       or 'No candidate identity provider' in viewer.btn_load_candidate.toolTip()),
                  'provider 为 None 时按钮禁用并给出配置原因')
            viewer.toggle_language()
            check('No candidate identity provider' in viewer.btn_load_candidate.toolTip(),
                  '切换英文时，缓存的候选不可用提示同步改为英文')
            viewer.toggle_language()
            check('未配置' in viewer.btn_load_candidate.toolTip(),
                  '切回中文时，候选不可用提示同步改为中文')

            # 3.5 运行中关闭窗口
            sup_close = _make_test_supervisor(root / 'sup4', slow_script)
            try:
                cur_src = viewer.study_document.series[viewer.active_series_uid].source
                req_cur = _build_vs_request(cur_src)
                started = viewer.start_candidate_mask_worker(
                    test_card, req_cur, supervisor=sup_close, protocol_test_only=True
                )
                closing_worker = viewer._candidate_worker
                check(started and closing_worker is not None, '关窗前启动后台候选任务')
                viewer.close()
                QApplication.processEvents()
                check(
                    viewer._candidate_worker is None and closing_worker.cancelled.is_set(),
                    '关闭窗口时在途候选线程与子进程已安全终止并回收',
                )
            finally:
                sup_close.shutdown(wait=True)


def _run_end_to_end_product_loop_for_case(
    label_prefix: str,
    dicom_dir: Path,
    work_root: Path,
) -> dict:
    """在指定 DICOM 序列上执行完整的 P3 候选接入 → 复核 → 采用 → 精修 → 3D → Undo → 保存恢复闭环。"""
    QApplication.instance() or QApplication(sys.argv[:1])
    ini_path = work_root / 'settings.ini'
    project_dir = work_root / 'projects'
    export_dir = work_root / 'exports'
    job_dir = work_root / 'worker_job'
    project_dir.mkdir(parents=True, exist_ok=True)
    export_dir.mkdir(parents=True, exist_ok=True)

    fast_script = work_root / 'fast_worker.py'
    _write_fake_worker_script(fast_script, sleep_seconds=0.0)
    supervisor = _make_test_supervisor(work_root / 'sup', fast_script)
    test_card = _admitted_test_vs_card()

    env_patch = {'MUI_PROJECT_SETTINGS_INI': str(ini_path)}
    with patch.dict(os.environ, env_patch):
        try:
            viewer = MedicalViewer(
                data_dir=str(dicom_dir),
                project_dir=str(project_dir),
                autosave=False,
                restore_recent=False,
            )
            viewer.export_dir = str(export_dir)
            viewer.show()
            QApplication.processEvents()

            doc = viewer.study_document
            sid = viewer.active_series_uid
            record = doc.series[sid]
            source = record.source
            shape = tuple(int(v) for v in source.volume.shape)

            # 构造确定性的源空间候选二值蒙版，并预写入模型空间供 fake worker 子进程读取
            req = _build_vs_request(source)
            prepared = prepare_vs_t1_image(req, source)
            cz, cy, cx = shape[0] // 2, shape[1] // 2, shape[2] // 2
            rz = max(2, min(4, shape[0] // 3))
            ry = max(4, min(10, shape[1] // 4))
            rx = max(4, min(10, shape[2] // 4))
            expected_candidate_zyx = np.zeros(shape, dtype=np.uint8)
            expected_candidate_zyx[
                max(0, cz - rz):min(shape[0], cz + rz),
                max(0, cy - ry):min(shape[1], cy + ry),
                max(0, cx - rx):min(shape[2], cx + rx),
            ] = 1
            model_mask_xyz = _source_mask_to_model(expected_candidate_zyx, prepared)
            np.save(work_root / 'expected_model_mask.npy', model_mask_xyz, allow_pickle=False)

            bound_artifact_path = export_dir / f'{label_prefix}_bound_candidate.npz'
            started = viewer.start_candidate_mask_worker(
                test_card,
                req,
                supervisor=supervisor,
                job_dir=job_dir,
                artifact_output_path=bound_artifact_path,
                protocol_test_only=True,
            )
            check(started, f'{label_prefix}: 启动后台候选推理任务')
            worker = viewer._candidate_worker
            if worker is not None and worker.isRunning():
                loop = QEventLoop()
                worker.finished.connect(loop.quit)
                loop.exec()
            QApplication.processEvents()

            # 1) 验证只读候选图层接入且未自动采用
            cand_version = viewer._last_candidate_version
            check(
                isinstance(cand_version, str)
                and cand_version.startswith('ai-')
                and cand_version in record.layers,
                f'{label_prefix}: 候选结果作为只读图层 {cand_version} 接入',
            )
            cand_layer = record.layers[cand_version]
            check(
                cand_layer.readonly is True
                and cand_layer.kind == 'lesion'
                and cand_layer.provenance['origin'] == 'candidate-model'
                and cand_layer.provenance['result_identity'] == RESULT_IDENTITY_LESION_CANDIDATE_MASK
                and cand_layer.provenance['requires_review'] is True
                and cand_layer.provenance['auto_adopted'] is False
                and cand_layer.provenance['type_status'] == 'unknown'
                and cand_layer.provenance['type_prediction'] is None
                and np.array_equal(cand_layer.mask, expected_candidate_zyx),
                f'{label_prefix}: {cand_version} 保持只读、requires_review=True、auto_adopted=False、type_status=unknown 且蒙版与源空间一致',
            )
            check(
                not record.working_mask.any() and len(doc.history) == 0,
                f'{label_prefix}: 接入候选不修改工作层、不压入 Undo 历史（默认不自动采用）',
            )
            check(
                viewer._display_layer_id == cand_version
                and viewer.btn_adopt_ai.isEnabled()
                and not viewer.btn_export_mask.isEnabled()
                and not viewer.btn_import_mask.isEnabled()
                and not viewer._view_editable(viewer.views[1])
                and ('类型未知' in viewer.cb_layers.currentText() or 'type unknown' in viewer.cb_layers.currentText())
                and ('未知' in viewer.lbl_layer_status.text() or 'unknown' in viewer.lbl_layer_status.text()),
                f'{label_prefix}: UI 进入只读候选复核状态（启用“采用”，禁用画笔编辑与工作蒙版导出，状态明确显示类型未知）',
            )

            # 2) 用户显式点击“采用此 AI 版本为工作结果”
            viewer.btn_adopt_ai.click()
            QApplication.processEvents()
            check(
                viewer._display_layer_id is None
                and record.active_layer_id == 'working-manual'
                and np.array_equal(viewer.volume_mask, expected_candidate_zyx)
                and record.layers['working-manual'].provenance.get('ai_version') == cand_version
                and record.layers['working-manual'].provenance.get('modified') is False
                and len(doc.history) == 1
                and viewer.btn_export_mask.isEnabled(),
                f'{label_prefix}: 显式点击采用后，候选拷贝到 working-manual 工作层并压入 Undo 栈',
            )

            # 3) 测试撤销采用 → 恢复空工作层，再重新采用
            viewer._undo_mask_edit()
            QApplication.processEvents()
            check(
                not viewer.volume_mask.any()
                and len(doc.history) == 0
                and np.array_equal(record.layers[cand_version].mask, expected_candidate_zyx),
                f'{label_prefix}: Ctrl+Z 可撤销采用动作，恢复空工作层且不破坏只读候选图层 ai-1',
            )
            # 切回只读候选图层并再次采用
            cand_idx = viewer.cb_layers.findData(cand_version)
            viewer.cb_layers.setCurrentIndex(cand_idx)
            viewer._on_layer_selected(cand_idx)
            viewer.btn_adopt_ai.click()
            QApplication.processEvents()
            adopted_count = int(np.count_nonzero(viewer.volume_mask))
            check(
                adopted_count == int(np.count_nonzero(expected_candidate_zyx)) and len(doc.history) == 1,
                f'{label_prefix}: 重新采用候选成功（体素数={adopted_count}）',
            )

            # 4) 三平面（Axial/Coronal/Sagittal）单体素画笔添加与单体素橡皮擦除精修
            viewer.switch_layout(2)
            viewer.btn_mpr.setChecked(True)
            QApplication.processEvents()
            for vid in (1, 2, 3):
                viewer.views[vid]['view'].brush_radius = 0

            # 在候选块外找一个可编辑体素做画笔添加 (+1)
            add_z = cz
            add_y = max(1, min(shape[1] - 2, cy + ry + 2))
            add_x = max(1, min(shape[2] - 2, cx))
            if viewer.volume_mask[add_z, add_y, add_x] != 0:
                add_y = 1
                add_x = 1
            viewer.current_3d_pos = [add_z, add_y, add_x]
            viewer.update_display()
            QApplication.processEvents()
            viewer.change_active_tool(TOOL_SEG_BRUSH)
            mapping_v1 = viewer.views[1].get('patient_plane')
            if mapping_v1 is not None:
                sx, sy, _ = mapping_v1.voxel_to_scene((add_z, add_y, add_x))
                pt_add = (sx + 0.5, sy + 0.5)
            else:
                pt_add = (float(add_x) + 0.5, float(add_y) + 0.5)
            viewer._capture_edit_context(1)
            viewer.handle_seg_paint(1, [pt_add], False)
            after_add_count = int(np.count_nonzero(viewer.volume_mask))
            check(
                after_add_count == adopted_count + 1
                and int(viewer.volume_mask[add_z, add_y, add_x]) == 1
                and set(np.unique(viewer.volume_mask)).issubset({0, 1})
                and record.layers['working-manual'].provenance.get('modified') is True,
                f'{label_prefix}: 画笔单体素精修 (+1) 成功且保持单一前景标签 1',
            )

            # 在候选块中心用橡皮擦除 1 个体素 (-1)
            viewer.current_3d_pos = [cz, cy, cx]
            viewer.update_display()
            QApplication.processEvents()
            viewer.change_active_tool(TOOL_SEG_ERASE)
            vid_erase = 2 if viewer._view_editable(viewer.views[2]) else 1
            mapping_erase = viewer.views[vid_erase].get('patient_plane')
            if mapping_erase is not None:
                ex, ey, _ = mapping_erase.voxel_to_scene((cz, cy, cx))
                pt_erase = (ex + 0.5, ey + 0.5)
            else:
                pt_erase = (float(cx) + 0.5, float(cy) + 0.5)
            viewer._capture_edit_context(vid_erase)
            viewer.handle_seg_paint(vid_erase, [pt_erase], True)
            after_erase_count = int(np.count_nonzero(viewer.volume_mask))
            check(
                after_erase_count == after_add_count - 1
                and int(viewer.volume_mask[cz, cy, cx]) == 0
                and np.array_equal(record.layers[cand_version].mask, expected_candidate_zyx),
                f'{label_prefix}: 橡皮单体素擦除 (-1) 成功且原始只读候选 ai-1 分毫无损',
            )

            # 5) 真实 3D 预览弹窗交互（拖拽旋转、视角按钮、STL 导出、验证不改变 mask）
            mask_before_3d = viewer.volume_mask.copy()
            dialog_stats = {'opened': False, 'rotated': False, 'stl_exported': False}

            def _drive_3d_dialog():
                dlg = next(
                    (w for w in QApplication.topLevelWidgets()
                     if isinstance(w, QDialog) and w.isVisible() and w.windowTitle().startswith('3D ·')),
                    None,
                )
                if dlg is None:
                    return
                dialog_stats['opened'] = True
                mesh_view = dlg.findChild(MeshView)
                if mesh_view is not None:
                    p0 = QPointF(180.0, 180.0)
                    p1 = QPointF(240.0, 150.0)
                    press = QMouseEvent(
                        QMouseEvent.Type.MouseButtonPress, p0, mesh_view.mapToGlobal(QPoint(180, 180)),
                        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                    )
                    move = QMouseEvent(
                        QMouseEvent.Type.MouseMove, p1, mesh_view.mapToGlobal(QPoint(240, 150)),
                        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                    )
                    release = QMouseEvent(
                        QMouseEvent.Type.MouseButtonRelease, p1, mesh_view.mapToGlobal(QPoint(240, 150)),
                        Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                    )
                    mesh_view.mousePressEvent(press)
                    mesh_view.mouseMoveEvent(move)
                    mesh_view.mouseReleaseEvent(release)
                    dialog_stats['rotated'] = (mesh_view.azimuth != 30.0)
                for btn in dlg.findChildren(QPushButton):
                    if btn.text() in ('Export STL', '导出 STL'):
                        btn.click()
                        dialog_stats['stl_exported'] = True
                        break
                dlg.accept()

            with patch.object(QMessageBox, 'information', return_value=QMessageBox.Ok):
                QTimer.singleShot(50, _drive_3d_dialog)
                viewer.show_mesh3d()
            stl_files = list(export_dir.glob('*.stl'))
            check(
                dialog_stats['opened']
                and dialog_stats['rotated']
                and dialog_stats['stl_exported']
                and len(stl_files) >= 1
                and np.array_equal(viewer.volume_mask, mask_before_3d),
                f'{label_prefix}: 采用精修后的病灶工作层进入真实 3D 弹窗旋转与 STL 导出通过，且不改写 mask',
            )

            # 6) 导出独立工作层 .npz 并保存 .miwproj 工程包
            working_npz_path = export_dir / f'{label_prefix}_working_lesion.npz'
            with patch.object(QMessageBox, 'information', return_value=QMessageBox.Ok):
                exported_ok = viewer.export_working_mask(str(working_npz_path))
            check(exported_ok and working_npz_path.is_file(), f'{label_prefix}: 导出精修后工作层独立 .npz 成功')

            saved_ok = viewer.save_project()
            project_path = Path(doc.project_path)
            check(saved_ok and project_path.is_file(), f'{label_prefix}: 保存 .miwproj 工程包成功')

            # 检查 .miwproj 内 summary.csv 的 type_status / type_prediction
            with zipfile.ZipFile(project_path) as zf:
                summary_rows = list(csv.DictReader(io.StringIO(zf.read('summary.csv').decode('utf-8'))))
            lesion_rows = [r for r in summary_rows if r['layer_id'] in (cand_version, 'working-manual')]
            check(
                len(lesion_rows) == 2
                and all(r['type_status'] == 'unknown' and r['type_prediction'] == '' for r in lesion_rows),
                f'{label_prefix}: .miwproj summary.csv 中只读候选与工作层的 type_status 均为 unknown、无伪造瘤种',
            )

            refined_mask_snapshot = viewer.volume_mask.copy()
            viewer.close()
            QApplication.processEvents()

            # 7) 普通启动自动恢复会话（restore_recent=True）并校验图层、来源、Undo
            restored_viewer = MedicalViewer(
                project_dir=str(project_dir),
                autosave=False,
                restore_recent=True,
            )
            restored_viewer.show()
            QApplication.processEvents()
            r_doc = restored_viewer.study_document
            r_rec = r_doc.series[restored_viewer.active_series_uid]
            check(
                restored_viewer.active_series_uid == sid
                and r_rec.active_layer_id == 'working-manual'
                and cand_version in r_rec.layers
                and r_rec.layers[cand_version].readonly is True
                and np.array_equal(r_rec.layers[cand_version].mask, expected_candidate_zyx)
                and np.array_equal(restored_viewer.volume_mask, refined_mask_snapshot)
                and len(r_doc.history) == 3,
                f'{label_prefix}: 普通启动自动恢复后完整还原 {cand_version} 只读候选、working-manual 精修结果及 3 步 Undo 历史',
            )
            # 在恢复后的会话上执行 Undo，验证擦除→画笔→采用均可逐步回退
            restored_viewer._undo_mask_edit()
            check(
                int(np.count_nonzero(restored_viewer.volume_mask)) == after_add_count,
                f'{label_prefix}: 重启恢复后第 1 次 Undo 还原被擦除体素',
            )
            restored_viewer._undo_mask_edit()
            check(
                int(np.count_nonzero(restored_viewer.volume_mask)) == adopted_count,
                f'{label_prefix}: 重启恢复后第 2 次 Undo 还原画笔新增体素',
            )
            restored_viewer._undo_mask_edit()
            check(
                not restored_viewer.volume_mask.any()
                and np.array_equal(r_rec.layers[cand_version].mask, expected_candidate_zyx),
                f'{label_prefix}: 重启恢复后第 3 次 Undo 撤销采用，工作层归零且只读候选仍完好',
            )
            restored_viewer.close()
            QApplication.processEvents()

            # 8) 在全新会话中检验默认 provider 对合成/训练重叠病例拒绝，并校验显式身份参数载入
            fresh_viewer = MedicalViewer(
                data_dir=str(dicom_dir),
                project_dir=str(work_root / 'fresh_projects'),
                autosave=False,
                restore_recent=False,
            )
            fresh_viewer.show()
            QApplication.processEvents()
            from tumor_model_admission import default_vs_t1_candidate_identity_provider
            check(
                fresh_viewer.candidate_identity_provider is default_vs_t1_candidate_identity_provider
                and default_vs_t1_candidate_identity_provider(source) is None,
                f'{label_prefix}: 默认 default_vs_t1_candidate_identity_provider 对未确认或训练集重叠序列拒绝返回身份（返回 None）',
            )
            ver2, bound2 = fresh_viewer.load_candidate_mask_artifact(
                bound_artifact_path, test_card, request=req, prepared=prepared
            )
            bound2_sha = bound2.mask_sha256
            check(
                isinstance(ver2, str)
                and ver2.startswith('ai-')
                and fresh_viewer._display_layer_id == ver2
                and np.array_equal(bound2.mask_zyx, expected_candidate_zyx)
                and not fresh_viewer.study_document.series[sid].working_mask.any(),
                f'{label_prefix}: load_candidate_mask_artifact 校验并载入只读候选产物成功',
            )
            fresh_viewer.close()
            QApplication.processEvents()

            loaded_working = load_working_mask_npz(working_npz_path)
            return {
                'case': label_prefix,
                'series_uid': sid,
                'shape': list(shape),
                'candidate_voxels': adopted_count,
                'refined_voxels': after_erase_count,
                'project_path': str(project_path),
                'working_npz_sha256': loaded_working['file_sha256'],
                'bound_candidate_mask_sha256': bound2_sha,
                'stl_file': stl_files[0].name,
            }
        finally:
            supervisor.shutdown(wait=True)


def test_synthetic_and_real_mri_product_loop() -> list[dict]:
    print('\n[4. 合成 MRI + 恢复真实 MRI (VS-SEG-002 / VS-SEG-003) 端到端产品闭环]')
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        syn_dir = _write_synthetic_mr_dicom_dir(
            root / 'synthetic_mr',
            shape=(12, 24, 24),
            directions=_orientations()['axial_lps'],
        )
        results.append(
            _run_end_to_end_product_loop_for_case('SYNTHETIC-MR', syn_dir, root / 'run_syn')
        )

        if os.path.isfile(_MANIFEST):
            with open(_MANIFEST, encoding='utf-8') as fh:
                manifest = json.load(fh)
            for case in manifest['cases']:
                pid = case['patient_id']
                case_dir = Path(_CASES_DIR) / case['dicom_path']
                results.append(
                    _run_end_to_end_product_loop_for_case(pid, case_dir, root / f'run_{pid}')
                )
        else:
            print(f'WARN: 未找到 {_MANIFEST}，跳过真实 MRI 病例部分')
    return results


class GoalP3CandidateProductLoopTests(unittest.TestCase):
    def test_01_result_identities_and_admission_gates(self):
        test_result_identities_and_admission_gates()

    def test_02_source_binding_and_artifact_negative_controls(self):
        test_source_binding_and_artifact_negative_controls()

    def test_03_qt_async_worker_lifecycle_and_race_controls(self):
        test_qt_async_worker_lifecycle_and_race_controls()

    def test_04_synthetic_and_real_mri_product_loop(self):
        results = test_synthetic_and_real_mri_product_loop()
        self.assertGreaterEqual(len(results), 1)


def main() -> int:
    _CHECKS.clear()
    test_result_identities_and_admission_gates()
    test_source_binding_and_artifact_negative_controls()
    test_qt_async_worker_lifecycle_and_race_controls()
    loop_results = test_synthetic_and_real_mri_product_loop()
    total, passed = len(_CHECKS), sum(_CHECKS)
    print(f'\nP3 候选结果进入软件验收汇总：{passed}/{total} 项通过（闭环病例数：{len(loop_results)}）')
    return 0 if passed == total else 1


if __name__ == '__main__':
    sys.exit(main())
