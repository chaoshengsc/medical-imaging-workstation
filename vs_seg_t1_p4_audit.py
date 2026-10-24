"""P4 VS-Seg T1 可执行准入与封存证据核查模块（不运行真实模型前向推理）。

本模块基于本地已固定的 KCL VS-Seg T1 权重、源码、产品空间适配器与已封存实验回执，
以纯确定性代码逐项核查：
1. 模型明确支持什么输入、模态、序列证据与适用人群；
2. 输入预处理（prepare_vs_t1_image）、模型空间（RAS xyz）与原始 DICOM 空间（LPS zyx）
   往返恢复（restore_vs_t1_mask）及 RTSTRUCT 轴修正真值是否逐位/逐体素对应；
3. 已有 44/45 留出测试集结果满足什么、VS-SEG-240 监护失败与 VS-SEG-002/003 训练集重叠
   如何严格隔离、当前还缺什么证据；
4. 下一阶段每一项缺口由哪个有界运行包（含具体病例、模型版本、资源上限、指标与停止条件）关闭。
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import statistics
from dataclasses import asdict
from pathlib import Path

import numpy as np

from study_data import read_series_directory
from tumor_model_admission import (
    AUTHOR_TEST_MANIFEST_SHA256,
    AUTHOR_TEST_PAIRING_SHA256,
    BIOMEDPARSE_CARD,
    KCL_VS_SEG_T1_CODE_COMMIT,
    KCL_VS_SEG_T1_MODEL_ID,
    KCL_VS_SEG_T1_POSTPROCESS_DIGEST,
    KCL_VS_SEG_T1_PREPROCESS_DIGEST,
    KCL_VS_SEG_T1_TASK_VARIANT,
    KCL_VS_SEG_T1_UPSTREAM_SPLIT_DIGEST,
    KCL_VS_SEG_T1_WEIGHT_DIGEST,
    OFFICIAL_VS_T1_MODEL_SPACE,
    RECOVERED_VS_MANIFEST_SHA256,
    VS_SEG_CARD,
    VSEvaluationEvidence,
    candidate_mask_admission,
    default_vs_t1_candidate_identity_provider,
    dicom_fields_sequence_evidence,
    engineering_readiness_admission,
    evidence_card_completeness,
    execution_request_admission,
    lesion_type_admission,
    product_execution_admission,
    qualify_contrast_enhanced_t1,
    validate_vs_evaluation_evidence,
    vs_request_digest,
)
from vs_seg_t1_adapter import (
    VST1PreparedImage,
    prepare_vs_t1_image,
    restore_vs_t1_mask,
)
from vs_seg_t1_worker import verify_kcl_assets

AUDIT_SCHEMA = 'mui-p4-vs-seg-t1-admission-audit-v1'
FULL_GRID_CORNER_MAX_ERROR_MM = 0.001


class P4AuditError(ValueError):
    """Raised when any P4 executable admission or evidence integrity check fails."""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _canonical_sha256(payload: object) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _npy_bytes_sha256(array: np.ndarray) -> str:
    buf = io.BytesIO()
    np.save(buf, array, allow_pickle=False)
    return hashlib.sha256(buf.getvalue()).hexdigest()


def _project_source_mask_to_model_xyz(mask_zyx: np.ndarray, prepared: VST1PreparedImage) -> np.ndarray:
    """Apply the exact forward permutation/flips of VST1PreparedImage to a zyx mask."""
    mask_xyz = np.transpose(np.asarray(mask_zyx, dtype=np.uint8), (2, 1, 0))
    model = np.transpose(mask_xyz, prepared.model_axis_to_source_axis)
    for model_axis, flip in enumerate(prepared.model_axis_flips):
        if flip:
            model = np.flip(model, axis=model_axis)
    return np.ascontiguousarray(model, dtype=np.uint8)


def load_nifti_zyx_uint8(nifti_gz_path: Path) -> np.ndarray:
    """Read an uncompressed/gzipped 3D uint8 NIfTI-1 mask into zyx order without nibabel."""
    import gzip

    raw = gzip.decompress(nifti_gz_path.read_bytes()) if nifti_gz_path.suffix == '.gz' else nifti_gz_path.read_bytes()
    if len(raw) < 352:
        raise P4AuditError(f'NIfTI file too short: {nifti_gz_path}')
    sizeof_hdr = int.from_bytes(raw[0:4], 'little')
    if sizeof_hdr != 348:
        raise P4AuditError(f'Unsupported NIfTI header size {sizeof_hdr} in {nifti_gz_path}')
    ndim = int.from_bytes(raw[40:42], 'little')
    nx = int.from_bytes(raw[42:44], 'little')
    ny = int.from_bytes(raw[44:46], 'little')
    nz = int.from_bytes(raw[46:48], 'little')
    datatype = int.from_bytes(raw[70:72], 'little')
    bitpix = int.from_bytes(raw[72:74], 'little')
    vox_offset = int(np.frombuffer(raw[108:112], dtype='<f4')[0])
    if ndim < 3 or datatype != 2 or bitpix != 8:
        raise P4AuditError(
            f'Expected 3D uint8 NIfTI mask in {nifti_gz_path}, got ndim={ndim} datatype={datatype} bitpix={bitpix}'
        )
    expected_voxels = nx * ny * nz
    payload = raw[vox_offset:vox_offset + expected_voxels]
    if len(payload) != expected_voxels:
        raise P4AuditError(f'Truncated NIfTI payload in {nifti_gz_path}')
    arr_xyz = np.frombuffer(payload, dtype=np.uint8).reshape((nx, ny, nz), order='F')
    return np.ascontiguousarray(np.transpose(arr_xyz, (2, 1, 0)), dtype=np.uint8)


def _summary_stats(values: list[float]) -> dict:
    if not values:
        raise P4AuditError('Cannot summarize empty metric list')
    return {
        'n': len(values),
        'mean': float(statistics.mean(values)),
        'median': float(statistics.median(values)),
        'min': float(min(values)),
        'max': float(max(values)),
    }


def _audit_supported_input_contract(annotation_root: Path) -> dict:
    recovered_manifest_path = annotation_root / 'recovered_vestibular_schwannoma_cases' / 'manifest.json'
    test_manifest_path = annotation_root / 'vs-seg-test-20260923' / 'manifest.json'
    test_pairing_path = annotation_root / 'vs-seg-test-20260923' / 'pairing.json'
    for required in (recovered_manifest_path, test_manifest_path, test_pairing_path):
        if not required.is_file():
            raise P4AuditError(f'Missing required source manifest: {required}')

    if _sha256_file(recovered_manifest_path) != RECOVERED_VS_MANIFEST_SHA256:
        raise P4AuditError('recovered_vestibular_schwannoma_cases manifest SHA-256 mismatch')
    if _sha256_file(test_manifest_path) != AUTHOR_TEST_MANIFEST_SHA256:
        raise P4AuditError('vs-seg-test-20260923 manifest.json SHA-256 mismatch')
    if _sha256_file(test_pairing_path) != AUTHOR_TEST_PAIRING_SHA256:
        raise P4AuditError('vs-seg-test-20260923 pairing.json SHA-256 mismatch')

    recovered_manifest = json.loads(recovered_manifest_path.read_text(encoding='utf-8'))
    test_manifest = json.loads(test_manifest_path.read_text(encoding='utf-8'))
    test_pairing = json.loads(test_pairing_path.read_text(encoding='utf-8'))

    recovered_cases = recovered_manifest.get('cases', [])
    if len(recovered_cases) != 2 or [c.get('patient_id') for c in recovered_cases] != ['VS-SEG-002', 'VS-SEG-003']:
        raise P4AuditError('Unexpected recovered_vestibular_schwannoma_cases inventory')

    quarantine_check = validate_vs_evaluation_evidence(
        VSEvaluationEvidence(
            case_ids=('VS-SEG-002', 'VS-SEG-003'),
            evidence_role='training-overlap-quarantine',
            upstream_split_digest=KCL_VS_SEG_T1_UPSTREAM_SPLIT_DIGEST,
        )
    )
    leak_check = validate_vs_evaluation_evidence(
        VSEvaluationEvidence(
            case_ids=('VS-SEG-002',),
            evidence_role='independent-performance',
            upstream_split_digest=KCL_VS_SEG_T1_UPSTREAM_SPLIT_DIGEST,
        )
    )
    if not quarantine_check.accepted or leak_check.accepted or 'training_overlap' not in leak_check.failed_gates:
        raise P4AuditError('Training-overlap quarantine gate failed verification')

    if test_manifest.get('author_split_sha256') != KCL_VS_SEG_T1_UPSTREAM_SPLIT_DIGEST:
        raise P4AuditError('vs-seg-test-20260923 manifest author_split_sha256 mismatch')
    if test_pairing.get('author_split_sha256') != KCL_VS_SEG_T1_UPSTREAM_SPLIT_DIGEST:
        raise P4AuditError('vs-seg-test-20260923 pairing author_split_sha256 mismatch')

    mr_downloads = [
        d for d in test_manifest.get('downloads', [])
        if isinstance(d, dict) and d.get('modality') == 'MR' and d.get('status') == 'downloaded_and_verified'
    ]
    paired_cases = test_pairing.get('cases', [])
    if len(mr_downloads) != 46 or len(paired_cases) != 46:
        raise P4AuditError(f'Expected 46 held-out MR test cases, got {len(mr_downloads)} downloads / {len(paired_cases)} pairings')

    dicom_text_ev = dicom_fields_sequence_evidence(
        source_binding=None,
        series_description='t1_fl3d_tra_gk_v1',
        contrast_bolus_agent='GADOVIST',
    )
    if qualify_contrast_enhanced_t1(dicom_text_ev, None).qualified:
        raise P4AuditError('DICOM text fields must never auto-confirm contrast-enhanced T1')

    return {
        'model_id': KCL_VS_SEG_T1_MODEL_ID,
        'model_version': KCL_VS_SEG_T1_CODE_COMMIT,
        'task_variant': KCL_VS_SEG_T1_TASK_VARIANT,
        'supported_modality': 'MR',
        'required_sequences': list(VS_SEG_CARD.required_sequences),
        'accepted_sequence_evidence_bases': ['human-reviewed-record', 'source-manifest'],
        'dicom_text_auto_confirm_rejected': True,
        'target_anatomy': VS_SEG_CARD.anatomy,
        'target_population': (
            'Patients with vestibular schwannoma undergoing Gamma Knife stereotactic radiosurgery '
            'planning with contrast-enhanced T1-weighted brain/IAC MRI (TCIA Vestibular-Schwannoma-SEG)'
        ),
        'spatial_and_intensity_contract': {
            'classic_single_frame_dicom_required': True,
            'full_grid_corner_max_error_mm': FULL_GRID_CORNER_MAX_ERROR_MM,
            'mr_rescale_identity': {'slope': 1.0, 'intercept': 0.0},
            'model_space_contract': asdict(OFFICIAL_VS_T1_MODEL_SPACE),
            'preprocess_digest': KCL_VS_SEG_T1_PREPROCESS_DIGEST,
            'postprocess_digest': KCL_VS_SEG_T1_POSTPROCESS_DIGEST,
        },
        'local_verified_inventory': {
            'training_overlap_quarantine_cases': ['VS-SEG-002', 'VS-SEG-003'],
            'training_overlap_quarantine_verified': True,
            'training_overlap_rejected_by_default_provider': True,
            'held_out_author_test_cases_total': 46,
            'held_out_pilot_case': 'VS-SEG-202',
            'held_out_batch_target_cases_count': 45,
            'author_split_sha256': KCL_VS_SEG_T1_UPSTREAM_SPLIT_DIGEST,
            'author_test_manifest_sha256': AUTHOR_TEST_MANIFEST_SHA256,
            'author_test_pairing_sha256': AUTHOR_TEST_PAIRING_SHA256,
            'recovered_manifest_sha256': RECOVERED_VS_MANIFEST_SHA256,
        },
        'default_provider_scope': (
            'default_vs_t1_candidate_identity_provider only resolves the 46 SHA-256-pinned '
            'held-out ceT1 series in local Annotation_Projects/vs-seg-test-20260923; '
            'quarantined training-overlap cases (VS-SEG-002/003) and any external/unconfirmed '
            'user DICOM series return None by default.'
        ),
    }


def _audit_assets_and_spatial_roundtrip(
    annotation_root: Path,
    *,
    verify_sample_dicom_inputs: bool = True,
) -> dict:
    model_dir = annotation_root / 'vs-seg-t1-20260923'
    probe_dir = model_dir / 'cpu-strict-load-20260923'
    weights_zip = model_dir / 'UNet2d5_Att_Hard_T1_final.zip'
    kcl_source = probe_dir / 'kcl_source'
    strict_load_path = probe_dir / 'strict-load-result.json'
    monai_crosscheck_path = probe_dir / 'product-adapter-monai-crosscheck.json'
    worker_probe_path = probe_dir / 'worker-contract-probe-result.json'
    vtk_crosscheck_path = annotation_root / 'vs-seg-test-20260923' / 'axis-corrected-vtk-crosscheck.json'

    for path in (weights_zip, strict_load_path, monai_crosscheck_path, worker_probe_path, vtk_crosscheck_path):
        if not path.is_file():
            raise P4AuditError(f'Missing model/spatial verification artifact: {path}')

    checkpoint_bytes = verify_kcl_assets(kcl_source, weights_zip)
    if hashlib.sha256(checkpoint_bytes).hexdigest() != KCL_VS_SEG_T1_WEIGHT_DIGEST:
        raise P4AuditError('Checkpoint SHA-256 mismatch against KCL_VS_SEG_T1_WEIGHT_DIGEST')

    strict_load = json.loads(strict_load_path.read_text(encoding='utf-8'))
    if (strict_load.get('status') != 'PASS_STRICT_LOAD_ONLY'
            or strict_load.get('checkpoint_sha256') != KCL_VS_SEG_T1_WEIGHT_DIGEST
            or strict_load.get('state_dict_entries') != 256
            or strict_load.get('state_dict_numel') != 3455790):
        raise P4AuditError('strict-load-result.json failed verification')

    monai_crosscheck = json.loads(monai_crosscheck_path.read_text(encoding='utf-8'))
    monai_cases = monai_crosscheck.get('cases', [])
    if (monai_crosscheck.get('status') != 'PASS_SYNTHETIC_PRODUCT_ADAPTER_MATCHES_MONAI_0_4'
            or len(monai_cases) != 5
            or not all(c.get('image_arrays_exact') is True and c.get('model_affine_matches_atol_1e-7') is True
                       for c in monai_cases)):
        raise P4AuditError('product-adapter-monai-crosscheck.json failed verification')

    worker_probe = json.loads(worker_probe_path.read_text(encoding='utf-8'))
    if (worker_probe.get('status') != 'PASS_WORKER_STRICT_LOAD_AND_SMALL_SYNTHETIC_MONAI_WINDOW'
            or worker_probe.get('fixed_kcl_checkpoint_strict_load') is not True):
        raise P4AuditError('worker-contract-probe-result.json failed verification')

    vtk_crosscheck = json.loads(vtk_crosscheck_path.read_text(encoding='utf-8'))
    vtk_cases = vtk_crosscheck.get('cases', [])
    if (vtk_crosscheck.get('status') != 'AXIS_CORRECTED_CROSSCHECK_COMPLETE'
            or vtk_crosscheck.get('test_case_count') != 46
            or len(vtk_cases) != 46
            or vtk_crosscheck.get('failures') != []
            or not all(c.get('status') == 'AXIS_CORRECTED_GEOMETRY_PASS'
                       and c.get('saved_mask_geometry_matches_t1') is True
                       for c in vtk_cases)):
        raise P4AuditError('axis-corrected-vtk-crosscheck.json failed verification')

    vtk_dices = [float(c['vtk_vs_rt_utils_dice_geometry_only']) for c in vtk_cases]

    live_series_checks = []
    if verify_sample_dicom_inputs:
        sample_specs = [
            (
                'VS-SEG-002',
                'training-overlap-quarantine',
                annotation_root / 'recovered_vestibular_schwannoma_cases' / 'dicom' / 'VS-SEG-002' / 't1',
                None,
                None,
            ),
            (
                'VS-SEG-202',
                'held-out-pilot',
                annotation_root / 'vs-seg-test-20260923' / 'rtutils-dicom' / 'case_202' / 't1',
                None,
                annotation_root / 'vs-seg-test-20260923' / 'rtutils-reference-masks-axis-corrected'
                / 'case_202' / 'VS-SEG-202_T1_reference_rtutils_axis_corrected.nii.gz',
            ),
            (
                'VS-SEG-203',
                'held-out-batch-20260924',
                annotation_root / 'vs-seg-test-20260923' / 'rtutils-dicom' / 'case_203' / 't1',
                annotation_root / 'vs-seg-t1-45-batch-20260924-evidence' / 'cases' / 'case_203' / 'run.json',
                annotation_root / 'vs-seg-test-20260923' / 'rtutils-reference-masks-axis-corrected'
                / 'case_203' / 'VS-SEG-203_T1_reference_rtutils_axis_corrected.nii.gz',
            ),
            (
                'VS-SEG-241',
                'held-out-batch-20260925',
                annotation_root / 'vs-seg-test-20260923' / 'rtutils-dicom' / 'case_241' / 't1',
                annotation_root / 'vs-seg-t1-10-batch-20260925-evidence' / 'cases' / 'case_241' / 'run.json',
                annotation_root / 'vs-seg-test-20260923' / 'rtutils-reference-masks-axis-corrected'
                / 'case_241' / 'VS-SEG-241_T1_reference_rtutils_axis_corrected.nii.gz',
            ),
        ]
        for case_id, role, dicom_dir, run_json_path, ref_path in sample_specs:
            series_list = read_series_directory(str(dicom_dir)).series
            if len(series_list) != 1:
                raise P4AuditError(f'Expected 1 DICOM series in {dicom_dir}, got {len(series_list)}')
            series = series_list[0]
            default_identity = default_vs_t1_candidate_identity_provider(series, manifest_root=annotation_root)
            if role == 'training-overlap-quarantine':
                if default_identity is not None:
                    raise P4AuditError(f'Default provider must reject quarantined training-overlap case {case_id}')
                identity = default_vs_t1_candidate_identity_provider(
                    series,
                    manifest_root=annotation_root,
                    allow_quarantined_training_overlap=True,
                )
            else:
                identity = default_identity
            if identity is None:
                raise P4AuditError(f'Candidate identity resolution returned None for {case_id}')
            card, req = identity
            prepared = prepare_vs_t1_image(req, series)
            binding_sha = _canonical_sha256(asdict(req.source_binding))
            input_sha = _npy_bytes_sha256(prepared.image_cxyz)

            sz, sy, sx = series.volume.shape
            cz, cy, cx = sz // 2, sy // 2, sx // 2
            dz, dy, dx = max(1, min(5, sz // 4)), max(1, min(10, sy // 4)), max(1, min(10, sx // 4))
            probe_mask = np.zeros(series.volume.shape, dtype=np.uint8)
            probe_mask[cz - dz:cz + dz, cy - dy:cy + dy, cx - dx:cx + dx] = 1
            restored = restore_vs_t1_mask(_project_source_mask_to_model_xyz(probe_mask, prepared), prepared, series)
            if not np.array_equal(restored.mask_zyx, probe_mask):
                raise P4AuditError(f'Mask spatial roundtrip failed on {case_id}')

            ref_roundtrip_exact = False
            if ref_path is not None:
                ref_mask = load_nifti_zyx_uint8(ref_path)
                restored_ref = restore_vs_t1_mask(
                    _project_source_mask_to_model_xyz(ref_mask, prepared), prepared, series
                )
                if not np.array_equal(restored_ref.mask_zyx, ref_mask):
                    raise P4AuditError(f'Reference NIfTI mask spatial roundtrip failed on {case_id}')
                ref_roundtrip_exact = True

            if run_json_path is not None:
                run_rec = json.loads(run_json_path.read_text(encoding='utf-8'))
                ref_sha = _sha256_file(ref_path) if ref_path is not None else None
                if (binding_sha != run_rec.get('source_binding_sha256')
                        or input_sha != run_rec.get('input_sha256')
                        or (ref_sha is not None and ref_sha != run_rec.get('reference_sha256'))):
                    raise P4AuditError(f'Live DICOM/preprocess/reference digest mismatch against sealed run.json for {case_id}')
                sealed_match = True
                sealed_status = 'verified_against_sealed_run_json'
            elif role == 'training-overlap-quarantine':
                sealed_match = False
                sealed_status = 'not_applicable_quarantined_training_overlap'
            else:
                sealed_match = False
                sealed_status = 'pilot_run_json_in_ephemeral_tmp_not_archived'

            live_series_checks.append({
                'case': case_id,
                'role': role,
                'quarantined_by_default_provider': role == 'training-overlap-quarantine',
                'series_instance_uid': series.series_uid,
                'source_shape_zyx': list(series.volume.shape),
                'prepared_shape_cxyz': list(prepared.image_cxyz.shape),
                'source_binding_sha256': binding_sha,
                'input_sha256': input_sha,
                'request_digest': vs_request_digest(req),
                'spatial_roundtrip_exact': True,
                'reference_mask_roundtrip_exact': ref_roundtrip_exact,
                'restored_shape_zyx': list(restored.source_shape_zyx),
                'matches_sealed_run_json': sealed_match,
                'sealed_run_json_status': sealed_status,
                'admitted_card_id': card.model_id,
            })

    return {
        'kcl_source_and_weights_verified': True,
        'kcl_source_commit': KCL_VS_SEG_T1_CODE_COMMIT,
        'checkpoint_sha256': KCL_VS_SEG_T1_WEIGHT_DIGEST,
        'state_dict_entries': strict_load['state_dict_entries'],
        'state_dict_numel': strict_load['state_dict_numel'],
        'monai_adapter_crosscheck_orientations': [c['synthetic_orientation'] for c in monai_cases],
        'monai_adapter_bit_exact': True,
        'worker_contract_probe_passed': True,
        'rtstruct_axis_correction': {
            'verified_cases': 46,
            'correction': 'transpose(2,0,1) from rt-utils (columns,rows,slices) to product (slices,rows,columns)',
            'vtk_vs_rt_utils_dice_summary': _summary_stats(vtk_dices),
        },
        'live_dicom_and_roundtrip_checks': live_series_checks,
    }


def _audit_sealed_evaluation_ledgers(annotation_root: Path) -> dict:
    batch45_dir = annotation_root / 'vs-seg-t1-45-batch-20260924-evidence'
    batch10_dir = annotation_root / 'vs-seg-t1-10-batch-20260925-evidence'
    manifest45_path = batch45_dir / 'manifest.json'
    manifest10_path = batch10_dir / 'manifest.json'
    for path in (manifest45_path, manifest10_path):
        if not path.is_file():
            raise P4AuditError(f'Missing sealed evaluation manifest: {path}')

    manifest45 = json.loads(manifest45_path.read_text(encoding='utf-8'))
    files45 = manifest45.get('files', {})
    if not isinstance(files45, dict) or len(files45) != 70:
        raise P4AuditError(f'Expected 70 file digests in {manifest45_path}, got {len(files45)}')
    for rel_str, expected_sha in files45.items():
        rel = Path(rel_str)
        if rel.is_absolute() or '..' in rel.parts:
            raise P4AuditError(f'Unsafe path in manifest45: {rel_str}')
        target = batch45_dir / rel
        if not target.is_file() or _sha256_file(target) != expected_sha:
            raise P4AuditError(f'File digest mismatch in 2026-09-24 evidence: {rel_str}')

    manifest10 = json.loads(manifest10_path.read_text(encoding='utf-8'))
    if manifest10.get('prior_evidence_manifest_sha256') != _sha256_file(manifest45_path):
        raise P4AuditError('2026-09-25 manifest prior_evidence_manifest_sha256 mismatch')
    files10 = manifest10.get('files', [])
    if not isinstance(files10, list) or len(files10) != 25:
        raise P4AuditError(f'Expected 25 file entries in {manifest10_path}, got {len(files10)}')
    for entry in files10:
        rel_str = entry.get('path', '')
        rel = Path(rel_str)
        if rel.is_absolute() or '..' in rel.parts:
            raise P4AuditError(f'Unsafe path in manifest10: {rel_str}')
        target = batch10_dir / rel
        if (not target.is_file()
                or target.stat().st_size != entry.get('bytes')
                or _sha256_file(target) != entry.get('sha256')):
            raise P4AuditError(f'File digest/size mismatch in 2026-09-25 evidence: {rel_str}')

    succeeded_cases = []
    for batch_label, root_dir in (('2026-09-24', batch45_dir), ('2026-09-25', batch10_dir)):
        for case_dir in sorted((root_dir / 'cases').glob('case_*')):
            run_data = json.loads((case_dir / 'run.json').read_text(encoding='utf-8'))
            case_num = int(run_data['case_number'])
            if case_num == 240:
                continue
            metrics_path = case_dir / 'metrics.json'
            if not metrics_path.is_file():
                raise P4AuditError(f'Missing metrics.json for completed case {case_num}')
            metrics_data = json.loads(metrics_path.read_text(encoding='utf-8'))
            if (run_data.get('status') != 'succeeded_metrics_exploratory'
                    or run_data.get('failure_code') is not None
                    or run_data.get('source_grid_restore_verified') is not True
                    or run_data.get('reference_read_before_inference') is not False
                    or run_data.get('reference_read_after_verified_success') is not True
                    or run_data.get('model_id') != KCL_VS_SEG_T1_MODEL_ID
                    or run_data.get('model_version') != KCL_VS_SEG_T1_CODE_COMMIT
                    or run_data.get('weights_sha256') != KCL_VS_SEG_T1_WEIGHT_DIGEST
                    or run_data.get('type_status') != 'unknown'
                    or run_data.get('type_scope') != 'no-prediction'
                    or run_data.get('type_prediction') != 'none'
                    or run_data.get('efficacy_metrics') != metrics_data):
                raise P4AuditError(f'Inconsistent or unverified run/metrics record for case_{case_num}')
            succeeded_cases.append({
                'batch': batch_label,
                'case': run_data['case'],
                'case_number': case_num,
                'dice': float(metrics_data['dice']),
                'hd95_mm': float(metrics_data['hd95_mm']),
                'prediction_voxels': int(metrics_data['prediction_voxels']),
                'reference_voxels': int(metrics_data['reference_voxels']),
                'prediction_false_positive_components_26': int(
                    metrics_data['prediction_false_positive_components_26']
                ),
                'reference_components_not_overlapping_prediction_26': int(
                    metrics_data['reference_components_not_overlapping_prediction_26']
                ),
                'inference_wall_seconds': float(run_data['inference_wall_seconds']),
                'sampled_peak_rss_bytes': int(run_data['sampled_peak_rss_bytes']),
            })

    if len(succeeded_cases) != 44 or len({c['case_number'] for c in succeeded_cases}) != 44:
        raise P4AuditError(f'Expected 44 unique completed held-out cases, got {len(succeeded_cases)}')

    run240_path = batch45_dir / 'cases' / 'case_240' / 'run.json'
    metrics240_path = batch45_dir / 'cases' / 'case_240' / 'metrics.json'
    run240 = json.loads(run240_path.read_text(encoding='utf-8'))
    if (run240.get('status') != 'resource_monitor_failed'
            or run240.get('failure_code') != 'rss_monitor_failed'
            or run240.get('metrics_status') != 'not_computed'
            or run240.get('reference_read_before_inference') is not False
            or metrics240_path.exists()):
        raise P4AuditError('VS-SEG-240 must be recorded as rss_monitor_failed without metrics or reference read')

    dices = [c['dice'] for c in succeeded_cases]
    hd95s = [c['hd95_mm'] for c in succeeded_cases]
    wall_secs = [c['inference_wall_seconds'] for c in succeeded_cases]
    peak_rss = [float(c['sampled_peak_rss_bytes']) for c in succeeded_cases]
    missed_ref = sum(c['reference_components_not_overlapping_prediction_26'] for c in succeeded_cases)
    fp_comp_cases = [c['case'] for c in succeeded_cases if c['prediction_false_positive_components_26'] > 0]

    return {
        'batch_20260924_files_verified': 70,
        'batch_20260925_files_verified': 25,
        'held_out_target_cases': 45,
        'completed_valid_cases': 44,
        'pilot_case_historical_doc_note': {
            'case': 'VS-SEG-202',
            'evidence_source': 'historical_pilot_record_in_docs_not_archived_in_annotation_projects',
            'included_in_44_case_computed_summary': False,
            'documented_dice': 0.9766775143,
            'documented_hd95_mm': 0.41015625,
            'documented_inference_wall_seconds': 308.25,
            'documented_sampled_peak_rss_bytes': 14986215424,
            'documented_prediction_voxels': 13000,
            'documented_reference_voxels': 12812,
            'documented_intersection_voxels': 12605,
            'role': (
                'Single-case 16 GiB feasibility pilot recorded in docs/annotation_tumor_plan.md; '
                'original /private/tmp/mui-vsseg-authorized-16gib-Dgfdxv receipts were not copied '
                'into Annotation_Projects, so all computed batch statistics below use only the 44 '
                'SHA-256-verified JSON receipts on disk.'
            ),
        },
        'on_disk_candidate_mask_artifacts': {
            'persisted_model_candidate_npz_count': 0,
            'persisted_historical_model_prediction_arrays_count': 0,
            'has_loadable_historical_model_candidate_mask': False,
            'ui_candidate_entry_status': 'provider_identity_wired_awaiting_real_model_candidate_artifact',
            'candidate_origin_semantics': 'self_declared_origin_tag_not_proof_of_model_execution',
            'reconstruction_request_package_id': 'PKG-P4-00',
            'explanation': (
                'Per privacy/storage rules during the 2026-09-24/25 batches, only the 95 JSON '
                'receipts (including per-case candidate_mask_sha256) were copied into '
                'Annotation_Projects; temporary /private/tmp restored-candidate-mask-zyx.npy arrays '
                'were not persisted. Having metrics.json/run.json does not equal having a loadable '
                'candidate mask, and reference annotations or synthetic fixtures must never be '
                'substituted for real model outputs. Connecting default_vs_t1_candidate_identity_provider '
                'only establishes verified sequence/model identity selection; true user-level candidate '
                'loading availability requires reconstructing and persisting a real model-produced .npz '
                'artifact under bounded package PKG-P4-00. Note also that candidate_origin is a '
                'self-declared origin statement in the .npz schema, not cryptographic proof that a '
                'model forward pass actually executed.'
            ),
        },
        'excluded_case_240': {
            'case': 'VS-SEG-240',
            'case_number': 240,
            'status': run240['status'],
            'failure_code': run240['failure_code'],
            'exit_code': run240['exit_code'],
            'metrics_status': run240['metrics_status'],
            'reference_read': False,
            'is_zero_dice_segmentation_failure': False,
            'explanation': (
                'Supervisor RSS monitor failed (rss_monitor_failed) at 264.537 s and terminated '
                'the worker (-15); no valid output mask was produced and the reference mask was '
                'never read. Must not be counted as a zero-Dice segmentation score.'
            ),
        },
        'combined_44_case_metrics': {
            'dice': _summary_stats(dices),
            'hd95_mm': _summary_stats(hd95s),
            'source_grid_restore_verified_count': 44,
            'missed_reference_components_total': missed_ref,
            'cases_with_false_positive_components_26': fp_comp_cases,
        },
        'cpu_resource_profile_44_cases': {
            'device': 'cpu',
            'threads': 1,
            'inference_wall_seconds': _summary_stats(wall_secs),
            'sampled_peak_rss_bytes': {
                'n': len(peak_rss),
                'min': int(min(peak_rss)),
                'median': int(statistics.median(peak_rss)),
                'max': int(max(peak_rss)),
                'stop_threshold_bytes': 16 * 1024**3,
            },
        },
    }


def _audit_admission_gates_and_packages(sealed_ledgers: dict) -> tuple[dict, list[dict]]:
    def _dec(d):
        return {'admitted': d.admitted, 'scope': d.scope, 'failed_gates': list(d.failed_gates)}

    vs_completeness = evidence_card_completeness(VS_SEG_CARD)
    vs_candidate = candidate_mask_admission(VS_SEG_CARD)
    vs_engineering = engineering_readiness_admission(VS_SEG_CARD)
    vs_exec_req = execution_request_admission(VS_SEG_CARD)
    vs_product = product_execution_admission(VS_SEG_CARD)
    vs_type = lesion_type_admission(VS_SEG_CARD)

    bm_completeness = evidence_card_completeness(BIOMEDPARSE_CARD)
    bm_candidate = candidate_mask_admission(BIOMEDPARSE_CARD)
    bm_product = product_execution_admission(BIOMEDPARSE_CARD)
    bm_type = lesion_type_admission(BIOMEDPARSE_CARD)

    if not vs_completeness.admitted or not vs_candidate.admitted:
        raise P4AuditError('VS_SEG_CARD must pass evidence_card_completeness and candidate_mask_admission')
    if vs_engineering.admitted or vs_exec_req.admitted or vs_product.admitted or vs_type.admitted:
        raise P4AuditError('VS_SEG_CARD must remain blocked for engineering/execution/product/lesion-type gates')
    if bm_candidate.admitted or bm_product.admitted or bm_type.admitted:
        raise P4AuditError('BIOMEDPARSE_CARD must remain rejected across all admission gates')

    n_valid = sealed_ledgers['completed_valid_cases']
    n_target = sealed_ledgers['held_out_target_cases']
    dice_s = sealed_ledgers['combined_44_case_metrics']['dice']
    hd95_s = sealed_ledgers['combined_44_case_metrics']['hd95_mm']
    missed_comp = sealed_ledgers['combined_44_case_metrics']['missed_reference_components_total']
    wall_s = sealed_ledgers['cpu_resource_profile_44_cases']['inference_wall_seconds']
    rss_s = sealed_ledgers['cpu_resource_profile_44_cases']['sampled_peak_rss_bytes']
    rss_min_gib = rss_s['min'] / (1024 ** 3)
    rss_med_gib = rss_s['median'] / (1024 ** 3)
    rss_max_gib = rss_s['max'] / (1024 ** 3)

    gates_report = {
        'VS_SEG_CARD': {
            'evidence_card_completeness': _dec(vs_completeness),
            'candidate_mask_admission': _dec(vs_candidate),
            'engineering_readiness_admission': _dec(vs_engineering),
            'execution_request_admission': _dec(vs_exec_req),
            'product_execution_admission': _dec(vs_product),
            'lesion_type_admission': _dec(vs_type),
        },
        'BIOMEDPARSE_CARD': {
            'evidence_card_completeness': _dec(bm_completeness),
            'candidate_mask_admission': _dec(bm_candidate),
            'product_execution_admission': _dec(bm_product),
            'lesion_type_admission': _dec(bm_type),
        },
        'remaining_gaps_for_vs_seg_t1': [
            {
                'gate': 'cpu_budget',
                'current_state': VS_SEG_CARD.cpu_budget.value,
                'satisfied_so_far': (
                    f'{n_valid}/{n_target} sealed held-out batch cases ran on CPU (threads=1) in '
                    f'{wall_s["min"]:.3f}–{wall_s["max"]:.3f} s (median {wall_s["median"]:.3f} s) '
                    f'with sampled peak RSS {rss_min_gib:.2f}–{rss_max_gib:.2f} GiB '
                    f'(median {rss_med_gib:.2f} GiB, < 16 GiB stop threshold).'
                ),
                'missing': (
                    f'VS-SEG-240 terminated due to rss_monitor_failed (-15), and {rss_max_gib:.2f} GiB '
                    'peak RSS requires explicit product hardware/resource budget sign-off.'
                ),
                'closing_package_id': 'PKG-P4-01',
            },
            {
                'gate': 'patient_validation',
                'current_state': VS_SEG_CARD.patient_validation.value,
                'satisfied_so_far': (
                    f'{n_valid}/{n_target} sealed held-out batch cases achieved Dice mean '
                    f'{dice_s["mean"]:.4f}, median {dice_s["median"]:.4f} '
                    f'(min {dice_s["min"]:.4f}, max {dice_s["max"]:.4f}) and HD95 mean '
                    f'{hd95_s["mean"]:.4f} mm, median {hd95_s["median"]:.4f} mm '
                    f'(min {hd95_s["min"]:.4f} mm, max {hd95_s["max"]:.4f} mm) with '
                    f'{missed_comp} missed reference components.'
                ),
                'missing': (
                    f'Single uncompleted held-out batch case VS-SEG-240 prevents freezing the '
                    f'complete {n_target}/{n_target} held-out batch ledger.'
                ),
                'closing_package_id': 'PKG-P4-02',
            },
            {
                'gate': 'negative_validation',
                'current_state': VS_SEG_CARD.negative_validation.value,
                'satisfied_so_far': 'Input contract rejects non-MR and unconfirmed sequences before inference.',
                'missing': (
                    'Zero tumor-free / normal contrast-enhanced T1 brain/IAC MRI cases have been '
                    'evaluated to measure patient-level false-positive rate.'
                ),
                'closing_package_id': 'PKG-P4-03',
            },
            {
                'gate': 'ood_rejection',
                'current_state': VS_SEG_CARD.ood_rejection.value,
                'satisfied_so_far': (
                    'Static DICOM geometry, modality, and sequence-evidence gates reject unconfirmed '
                    'or non-ceT1 series.'
                ),
                'missing': (
                    'No non-VS brain tumor ceT1 cohort (e.g., meningioma/glioma/metastasis) has been '
                    'evaluated to characterize OOD false activation vs abstention.'
                ),
                'closing_package_id': 'PKG-P4-04',
            },
            {
                'gate': 'type_region_binding',
                'current_state': VS_SEG_CARD.type_region_binding.value,
                'satisfied_so_far': (
                    'Product UI, .miwproj storage, and qualify_lesion_type_prediction strictly enforce '
                    'type_status="unknown" and type_scope="no-prediction" for VS-Seg outputs.'
                ),
                'missing': (
                    'VS-Seg is a single-target binary segmenter with no multi-class tumor-type head; '
                    'per-lesion type identification requires a dedicated lesion-type model or head in P5.'
                ),
                'closing_package_id': 'PKG-P5-01',
            },
        ],
    }

    packages = [
        {
            'package_id': 'PKG-P4-00',
            'title': '历史已验证留出病例（VS-SEG-203）真实模型候选 .npz 有界重建与落盘申请包',
            'closes_gates': ['on_disk_real_model_candidate_artifact'],
            'requires_user_authorization': True,
            'cases': ['VS-SEG-203'],
            'model_id': KCL_VS_SEG_T1_MODEL_ID,
            'model_version': KCL_VS_SEG_T1_CODE_COMMIT,
            'weights_sha256': KCL_VS_SEG_T1_WEIGHT_DIGEST,
            'resource_limits': {
                'device': 'cpu',
                'threads': 1,
                'sampled_process_group_rss_stop_bytes': 16 * 1024**3,
                'rss_poll_interval_seconds': 0.5,
                'timeout_seconds': 900,
            },
            'metrics': [
                'worker_outcome',
                'restored_candidate_mask_sha256_matches_sealed_run_json (88d2355d7d616675991e20cab536b4ef6671b6e67a409c472ec7dc9862b1a5dd)',
                'persisted_bound_candidate_npz_ui_load_and_review',
            ],
            'stopping_conditions': [
                'Single execution only (max_attempts=1) on held-out VS-SEG-203.',
                'Restored mask SHA-256 must match sealed run.json candidate_mask_sha256.',
                'Never substitute RTSTRUCT reference masks or synthetic fixtures as real model candidates.',
            ],
        },
        {
            'package_id': 'PKG-P4-01',
            'title': 'VS-SEG-240 单例补齐与 RSS 监护复核包',
            'closes_gates': ['cpu_budget', 'patient_validation'],
            'requires_user_authorization': True,
            'cases': ['VS-SEG-240'],
            'model_id': KCL_VS_SEG_T1_MODEL_ID,
            'model_version': KCL_VS_SEG_T1_CODE_COMMIT,
            'weights_sha256': KCL_VS_SEG_T1_WEIGHT_DIGEST,
            'resource_limits': {
                'device': 'cpu',
                'threads': 1,
                'sampled_process_group_rss_stop_bytes': 16 * 1024**3,
                'rss_poll_interval_seconds': 0.5,
                'timeout_seconds': 900,
            },
            'metrics': [
                'worker_outcome',
                'sampled_peak_rss_bytes',
                'inference_wall_seconds',
                'source_grid_restore_verified',
                'dice',
                'hd95_mm',
                'prediction_false_positive_components_26',
            ],
            'stopping_conditions': [
                'Single execution only (max_attempts=1); no retry on timeout or RSS limit.',
                'Reference NIfTI mask must not be read before worker verification succeeds.',
                'No threshold, window, or post-processing changes.',
            ],
        },
        {
            'package_id': 'PKG-P4-02',
            'title': '45/45 留出批次阳性队列（VS-SEG-203..250）患者级指标封存与硬件预算签收包',
            'closes_gates': ['patient_validation', 'cpu_budget'],
            'requires_user_authorization': False,
            'cases': [f'VS-SEG-{n}' for n in range(203, 251) if n not in (208, 219, 227)],
            'model_id': KCL_VS_SEG_T1_MODEL_ID,
            'model_version': KCL_VS_SEG_T1_CODE_COMMIT,
            'weights_sha256': KCL_VS_SEG_T1_WEIGHT_DIGEST,
            'resource_limits': {'device': 'cpu', 'new_model_forward_calls': 0},
            'metrics': [
                '45/45 batch patient-level Dice mean/median/IQR/min/max',
                '45/45 batch patient-level HD95 (mm) mean/median/IQR/min/max',
                'CPU wall-clock P50/P95/max and sampled peak RSS P50/P95/max',
            ],
            'stopping_conditions': [
                'Runs only after PKG-P4-01 produces a verified run.json + metrics.json for VS-SEG-240.',
                'Pilot case VS-SEG-202 and quarantined training-overlap cases VS-SEG-002/003 remain strictly separated.',
            ],
        },
        {
            'package_id': 'PKG-P4-03',
            'title': '无肿瘤阴性 ceT1 脑/内听道 MRI 假阳性核查包',
            'closes_gates': ['negative_validation'],
            'requires_user_authorization': True,
            'cases': ['fixed_negative_cet1_cohort (N>=20 confirmed tumor-free ceT1 brain MRI series)'],
            'model_id': KCL_VS_SEG_T1_MODEL_ID,
            'model_version': KCL_VS_SEG_T1_CODE_COMMIT,
            'weights_sha256': KCL_VS_SEG_T1_WEIGHT_DIGEST,
            'resource_limits': {
                'device': 'cpu',
                'threads': 1,
                'sampled_process_group_rss_stop_bytes': 16 * 1024**3,
                'timeout_seconds_per_case': 900,
            },
            'metrics': [
                'patient_level_false_positive_rate',
                'false_positive_voxels_per_case',
                'false_positive_volume_ml_per_case',
                'false_positive_components_26_per_case',
            ],
            'stopping_conditions': [
                'Cohort manifest and SHA-256 digests must be frozen before first case inference.',
                'Single pass without post-hoc minimum-volume filtering or threshold tuning.',
            ],
        },
        {
            'package_id': 'PKG-P4-04',
            'title': '非前庭神经鞘瘤（脑膜瘤/胶质瘤/转移瘤）ceT1 OOD 边界核查包',
            'closes_gates': ['ood_rejection'],
            'requires_user_authorization': True,
            'cases': ['fixed_non_vs_brain_tumor_cet1_cohort (N>=20 confirmed non-VS brain tumor ceT1 series)'],
            'model_id': KCL_VS_SEG_T1_MODEL_ID,
            'model_version': KCL_VS_SEG_T1_CODE_COMMIT,
            'weights_sha256': KCL_VS_SEG_T1_WEIGHT_DIGEST,
            'resource_limits': {
                'device': 'cpu',
                'threads': 1,
                'sampled_process_group_rss_stop_bytes': 16 * 1024**3,
                'timeout_seconds_per_case': 900,
            },
            'metrics': [
                'ood_false_activation_rate',
                'ood_predicted_voxels_distribution',
                'ui_warning_and_type_unknown_preservation',
            ],
            'stopping_conditions': [
                'Any non-empty mask on non-VS tumors must remain labeled type_status="unknown" (never "VS").',
                'No prompt/threshold tuning across cases.',
            ],
        },
        {
            'package_id': 'PKG-P5-01',
            'title': 'P5 逐病灶具体肿瘤类型识别独立准入包',
            'closes_gates': ['type_region_binding'],
            'requires_user_authorization': True,
            'cases': ['multi_class_brain_tumor_cohort_with_pathology_or_radiology_reference'],
            'model_id': 'pending-p5-lesion-type-classifier',
            'model_version': 'pending-p5-freeze',
            'weights_sha256': 'pending',
            'resource_limits': {'device': 'cpu', 'threads': 1},
            'metrics': [
                'per_lesion_macro_f1',
                'per_class_sensitivity_specificity',
                'calibration_ece',
                'abstention_rate_on_unknown_types',
            ],
            'stopping_conditions': [
                'Must bind predictions to (lesion_id, result_version, mask_sha256, source_binding).',
                'Study-level max score, prompt text, or segmentation target name ("vestibular schwannoma") '
                'remain permanently prohibited as lesion-type sources.',
            ],
        },
    ]
    return gates_report, packages


def audit_vs_seg_p4_admission(
    project_root: str | Path | None = None,
    *,
    verify_sample_dicom_inputs: bool = True,
) -> dict:
    """Run the complete deterministic P4 VS-Seg T1 admission and evidence audit."""
    root = (
        Path(project_root).expanduser().resolve()
        if project_root is not None
        else Path(__file__).resolve().parent
    )
    annotation_root = root / 'Annotation_Projects'
    if not annotation_root.is_dir():
        raise P4AuditError(f'Annotation_Projects directory not found under {root}')

    input_contract = _audit_supported_input_contract(annotation_root)
    assets_and_roundtrip = _audit_assets_and_spatial_roundtrip(
        annotation_root,
        verify_sample_dicom_inputs=verify_sample_dicom_inputs,
    )
    sealed_ledgers = _audit_sealed_evaluation_ledgers(annotation_root)
    gates_report, packages = _audit_admission_gates_and_packages(sealed_ledgers)

    return {
        'schema': AUDIT_SCHEMA,
        'status': 'PASS_CANDIDATE_REVIEW_ADMITTED_PRODUCT_EXECUTION_GATED',
        'supported_input_contract': input_contract,
        'model_assets_and_spatial_roundtrip': assets_and_roundtrip,
        'sealed_evaluation_evidence': sealed_ledgers,
        'admission_gates_and_gaps': gates_report,
        'bounded_verification_packages': packages,
        'supervisor_concurrency_contract': {
            'method': 'VSWorkerSupervisor.start(staged_job, case_token=...)',
            'on_existing_active_job': 'supersedes_existing_job_never_rejects_new_job',
            'different_case_token_outcome': 'stale',
            'same_case_token_outcome': 'cancelled',
            'handle_scoped_cancel': 'VSWorkerSupervisor.cancel(handle) cancels only that handle',
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Run P4 VS-Seg T1 executable admission audit.')
    parser.add_argument('--output', type=Path, default=None, help='Optional JSON report output path.')
    parser.add_argument(
        '--skip-live-dicom',
        action='store_true',
        help='Skip live DICOM series rebuild and input_sha256 cross-check.',
    )
    args = parser.parse_args(argv)

    report = audit_vs_seg_p4_admission(verify_sample_dicom_inputs=not args.skip_live_dicom)
    serialized = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False)
    if args.output is not None:
        out_path = args.output.expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(serialized + '\n', encoding='utf-8')
    print(serialized)
    return 0


__all__ = [
    'AUDIT_SCHEMA',
    'P4AuditError',
    'audit_vs_seg_p4_admission',
    'load_nifti_zyx_uint8',
    'main',
]


if __name__ == '__main__':
    raise SystemExit(main())
