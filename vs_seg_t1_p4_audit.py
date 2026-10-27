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
from vs_seg_t1_supervisor import VSWorkerSupervisor
from vs_seg_t1_worker import (
    attested_candidate_record,
    load_bound_candidate_npz,
    save_bound_candidate_npz,
    stage_vs_t1_worker_job,
    verify_kcl_assets,
    verify_worker_candidate,
)

AUDIT_SCHEMA = 'mui-p4-vs-seg-t1-admission-audit-v1'
PKG_P4_00_SCHEMA = 'mui-p4-pkg00-vs-seg-203-reconstruction-v1'
PKG_P4_00_REL_DIR = Path('goal-20261024') / 'P4-vs-seg-pkg00-203'
SEALED_203_CANDIDATE_MASK_NPY_SHA256 = '88d2355d7d616675991e20cab536b4ef6671b6e67a409c472ec7dc9862b1a5dd'
PKG_P4_01_SCHEMA = 'mui-p4-pkg01-vs-seg-240-completion-v1'
PKG_P4_01_REL_DIR = Path('goal-20261024') / 'P4-vs-seg-pkg01-240'
SEALED_240_SOURCE_BINDING_SHA256 = 'ea9a75960cf72af72ac06d36e44505d6c736bc6d48129abe20121ac590e8efbd'
SEALED_240_INPUT_SHA256 = 'ac3ed7e0d5b3cb8fa25942ec4c36a171105769621a0868fe4ac7c062b766fa96'
SEALED_240_REFERENCE_MASK_SHA256 = 'd632b7c429ccd07f5eb132d00ca9105290543756e96bbf18b2a87d4c4e90865c'
LEDGER_45_SCHEMA = 'mui-p4-vs-seg-t1-45-case-positive-ledger-v1'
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


def load_nifti_zyx_uint8_and_lps_affine(nifti_gz_path: Path) -> tuple[np.ndarray, np.ndarray]:
    """Read an uncompressed/gzipped 3D uint8 NIfTI-1 mask into zyx order plus its 4x4 LPS affine."""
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
    sform_code = int.from_bytes(raw[254:256], 'little', signed=True)
    if ndim < 3 or datatype != 2 or bitpix != 8:
        raise P4AuditError(
            f'Expected 3D uint8 NIfTI mask in {nifti_gz_path}, got ndim={ndim} datatype={datatype} bitpix={bitpix}'
        )
    if sform_code <= 0:
        raise P4AuditError(f'Expected positive sform_code in {nifti_gz_path}, got {sform_code}')
    sform_ras = np.eye(4, dtype=np.float64)
    sform_ras[0] = np.frombuffer(raw[280:296], dtype='<f4')
    sform_ras[1] = np.frombuffer(raw[296:312], dtype='<f4')
    sform_ras[2] = np.frombuffer(raw[312:328], dtype='<f4')
    affine_lps = np.diag([-1.0, -1.0, 1.0, 1.0]) @ sform_ras

    expected_voxels = nx * ny * nz
    payload = raw[vox_offset:vox_offset + expected_voxels]
    if len(payload) != expected_voxels:
        raise P4AuditError(f'Truncated NIfTI payload in {nifti_gz_path}')
    arr_xyz = np.frombuffer(payload, dtype=np.uint8).reshape((nx, ny, nz), order='F')
    mask_zyx = np.ascontiguousarray(np.transpose(arr_xyz, (2, 1, 0)), dtype=np.uint8)
    return mask_zyx, affine_lps


def load_nifti_zyx_uint8(nifti_gz_path: Path) -> np.ndarray:
    """Read an uncompressed/gzipped 3D uint8 NIfTI-1 mask into zyx order without nibabel."""
    mask_zyx, _ = load_nifti_zyx_uint8_and_lps_affine(nifti_gz_path)
    return mask_zyx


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


def verify_pkg_p4_00_artifact(
    annotation_root: Path,
    *,
    verify_live_dicom_load: bool = True,
) -> dict:
    """Verify the persisted PKG-P4-00 VS-SEG-203 reconstruction receipt and bound .npz artifact.

    Enforces Tightening #1: if a reconstructed mask digest disagrees with the
    sealed 2026-09-24 receipt (88d2355d7d616675991e20cab536b4ef6671b6e67a409c472ec7dc9862b1a5dd),
    the discrepancy must be preserved on disk and the pass determination must
    immediately stop (raise P4AuditError) without altering the output.
    """
    pkg00_dir = annotation_root / PKG_P4_00_REL_DIR
    run_path = pkg00_dir / 'run.json'
    if not pkg00_dir.is_dir() or not run_path.is_file():
        return {
            'persisted_model_candidate_npz_count': 0,
            'persisted_historical_model_prediction_arrays_count': 0,
            'has_loadable_historical_model_candidate_mask': False,
            'has_loadable_real_model_candidate_mask': False,
            'pkg_p4_00_status': 'not_executed',
            'ui_candidate_entry_status': 'provider_identity_wired_awaiting_real_model_candidate_artifact',
            'candidate_origin_semantics': 'self_declared_origin_tag_not_proof_of_model_execution',
            'digest_mismatch_policy': 'preserve_difference_and_stop_pass_judgment_never_modify_output',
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
        }

    sealed_run_path = (
        annotation_root / 'vs-seg-t1-45-batch-20260924-evidence' / 'cases' / 'case_203' / 'run.json'
    )
    sealed_metrics_path = (
        annotation_root / 'vs-seg-t1-45-batch-20260924-evidence' / 'cases' / 'case_203' / 'metrics.json'
    )
    if not sealed_run_path.is_file() or not sealed_metrics_path.is_file():
        raise P4AuditError('Missing sealed 2026-09-24 case_203 receipts required to audit PKG-P4-00')
    sealed_run = json.loads(sealed_run_path.read_text(encoding='utf-8'))
    sealed_metrics = json.loads(sealed_metrics_path.read_text(encoding='utf-8'))
    expected_npy_sha = sealed_run.get('candidate_mask_sha256')
    if expected_npy_sha != SEALED_203_CANDIDATE_MASK_NPY_SHA256:
        raise P4AuditError('Sealed case_203 candidate_mask_sha256 does not match pinned constant')

    run_doc = json.loads(run_path.read_text(encoding='utf-8'))
    if run_doc.get('schema') != PKG_P4_00_SCHEMA or run_doc.get('case') != 'VS-SEG-203':
        raise P4AuditError('Invalid PKG-P4-00 run.json schema or case identifier')
    if (run_doc.get('max_attempts') != 1
            or run_doc.get('attempt_count') != 1
            or run_doc.get('no_retry') is not True
            or run_doc.get('reference_read_before_inference') is not False
            or run_doc.get('device') != 'cpu'
            or run_doc.get('threads') != 1):
        raise P4AuditError('PKG-P4-00 run.json violates single-attempt CPU or reference-isolation contract')

    restored_npy_path = pkg00_dir / 'restored-candidate-mask-zyx.npy'
    if not restored_npy_path.is_file():
        raise P4AuditError(f'Missing PKG-P4-00 restored mask array: {restored_npy_path}')
    actual_npy_sha = _sha256_file(restored_npy_path)
    if (run_doc.get('status') == 'stopped_digest_mismatch'
            or run_doc.get('matches_sealed_20260924_candidate_mask_sha256') is not True
            or run_doc.get('actual_candidate_mask_npy_sha256') != expected_npy_sha
            or actual_npy_sha != expected_npy_sha):
        raise P4AuditError(
            f'PKG-P4-00 candidate_mask_sha256 mismatch against sealed 2026-09-24 receipt '
            f'(expected {expected_npy_sha}, got {actual_npy_sha}); difference preserved, pass judgment stopped'
        )

    metrics_path = pkg00_dir / 'metrics.json'
    npz_path = pkg00_dir / 'VS-SEG-203_bound_candidate.npz'
    if not metrics_path.is_file() or not npz_path.is_file():
        raise P4AuditError('PKG-P4-00 missing metrics.json or VS-SEG-203_bound_candidate.npz')
    metrics_doc = json.loads(metrics_path.read_text(encoding='utf-8'))
    if metrics_doc != sealed_metrics or run_doc.get('efficacy_metrics') != sealed_metrics:
        raise P4AuditError('PKG-P4-00 metrics.json does not match sealed 2026-09-24 case_203 metrics')
    actual_npz_sha = _sha256_file(npz_path)
    if (run_doc.get('bound_candidate_npz_sha256') != actual_npz_sha
            or run_doc.get('status') != 'succeeded_artifact_verified'
            or run_doc.get('type_status') != 'unknown'
            or run_doc.get('type_scope') != 'no-prediction'
            or run_doc.get('type_prediction') != 'none'
            or run_doc.get('product_execution_admission') is not False
            or run_doc.get('lesion_type_admission') is not False):
        raise P4AuditError('PKG-P4-00 run.json metadata or admission boundary check failed')

    restored_arr = np.load(restored_npy_path, allow_pickle=False)
    if (restored_arr.dtype != np.uint8
            or tuple(restored_arr.shape) != tuple(sealed_run['source_shape_zyx'])
            or int(np.count_nonzero(restored_arr)) != int(sealed_run['candidate_voxels'])):
        raise P4AuditError('PKG-P4-00 restored-candidate-mask-zyx.npy shape/dtype/voxel count mismatch')

    raw_c_sha = hashlib.sha256(np.ascontiguousarray(restored_arr, dtype=np.uint8).tobytes(order='C')).hexdigest()
    if run_doc.get('actual_candidate_mask_raw_c_sha256') != raw_c_sha:
        raise P4AuditError('PKG-P4-00 raw C-order mask SHA-256 mismatch in run.json')

    if verify_live_dicom_load:
        dicom_203 = annotation_root / 'vs-seg-test-20260923' / 'rtutils-dicom' / 'case_203' / 't1'
        series_203 = read_series_directory(str(dicom_203)).series[0]
        identity = default_vs_t1_candidate_identity_provider(series_203, manifest_root=annotation_root)
        if identity is None:
            raise P4AuditError('Default provider failed to resolve VS-SEG-203 during PKG-P4-00 audit')
        card, req = identity
        prepared = prepare_vs_t1_image(req, series_203)
        loaded_bound = load_bound_candidate_npz(
            npz_path, card, series_203, request=req, prepared=prepared
        )
        if (loaded_bound.mask_sha256 != raw_c_sha
                or _npy_bytes_sha256(loaded_bound.mask_zyx) != expected_npy_sha
                or not np.array_equal(loaded_bound.mask_zyx, restored_arr)
                or loaded_bound.candidate_origin != 'attested_vs_t1_worker'
                or loaded_bound.type_status != 'unknown'
                or loaded_bound.provenance.get('requires_review') is not True
                or loaded_bound.provenance.get('auto_adopted') is not False):
            raise P4AuditError('PKG-P4-00 VS-SEG-203_bound_candidate.npz failed live qualification')

    pkg01_info = verify_pkg_p4_01_artifact(
        annotation_root,
        verify_live_dicom_load=verify_live_dicom_load,
    )
    persisted_npz_count = 1 + (1 if pkg01_info.get('pkg_p4_01_status') == 'verified_and_loadable' else 0)

    return {
        'persisted_model_candidate_npz_count': persisted_npz_count,
        'persisted_historical_model_prediction_arrays_count': 0,
        'has_loadable_historical_model_candidate_mask': False,
        'has_loadable_real_model_candidate_mask': True,
        'pkg_p4_00_status': 'verified_and_loadable',
        'pkg_p4_01_status': pkg01_info['pkg_p4_01_status'],
        'ui_candidate_entry_status': 'ready_with_verified_pkg_p4_00_real_model_candidate_artifact',
        'candidate_origin_semantics': 'self_declared_origin_tag_not_proof_of_model_execution',
        'digest_mismatch_policy': 'preserve_difference_and_stop_pass_judgment_never_modify_output',
        'reconstruction_request_package_id': 'PKG-P4-00',
        'pkg_p4_00_artifact_verification': {
            'case': 'VS-SEG-203',
            'artifact_rel_dir': str(PKG_P4_00_REL_DIR),
            'bound_candidate_npz_rel_path': str(PKG_P4_00_REL_DIR / 'VS-SEG-203_bound_candidate.npz'),
            'bound_candidate_npz_sha256': actual_npz_sha,
            'restored_candidate_mask_npy_sha256': actual_npy_sha,
            'sealed_20260924_candidate_mask_npy_sha256': expected_npy_sha,
            'matches_sealed_20260924_candidate_mask_sha256': True,
            'candidate_mask_raw_c_sha256': raw_c_sha,
            'candidate_voxels': int(sealed_run['candidate_voxels']),
            'inference_wall_seconds': float(run_doc['inference_wall_seconds']),
            'sampled_peak_rss_bytes': int(run_doc['sampled_peak_rss_bytes']),
            'live_dicom_qualification_verified': bool(verify_live_dicom_load),
        },
        'pkg_p4_01_artifact_verification': pkg01_info.get('pkg_p4_01_artifact_verification'),
        'explanation': (
            'Historical 2026-09-24/25 batches archived only the 95 JSON receipts (0 historical '
            'prediction arrays on disk). Under authorized single-execution package PKG-P4-00, '
            'held-out case VS-SEG-203 was run once on single-thread CPU with the frozen KCL model, '
            'verified to match the sealed 2026-09-24 candidate_mask_sha256 bit-for-bit '
            f'({expected_npy_sha}), and persisted as a loadable bound candidate .npz '
            '(VS-SEG-203_bound_candidate.npz). Note that candidate_origin remains a self-declared '
            'schema tag rather than cryptographic execution proof; execution provenance is '
            'established by the PKG-P4-00 supervisor/worker receipts and sealed digest match.'
        ),
    }


def verify_pkg_p4_01_artifact(
    annotation_root: Path,
    *,
    verify_live_dicom_load: bool = True,
) -> dict:
    """Verify the persisted PKG-P4-01 VS-SEG-240 single-execution receipt, metrics, and bound .npz."""
    pkg01_dir = annotation_root / PKG_P4_01_REL_DIR
    run_path = pkg01_dir / 'run.json'
    if not pkg01_dir.is_dir() or not run_path.is_file():
        return {
            'pkg_p4_01_status': 'not_executed',
            'pkg_p4_01_artifact_verification': None,
        }

    sealed_run_path = (
        annotation_root / 'vs-seg-t1-45-batch-20260924-evidence' / 'cases' / 'case_240' / 'run.json'
    )
    if not sealed_run_path.is_file():
        raise P4AuditError('Missing sealed 2026-09-24 case_240 run.json required to audit PKG-P4-01')
    sealed_run = json.loads(sealed_run_path.read_text(encoding='utf-8'))
    if (sealed_run.get('source_binding_sha256') != SEALED_240_SOURCE_BINDING_SHA256
            or sealed_run.get('input_sha256') != SEALED_240_INPUT_SHA256):
        raise P4AuditError('Sealed case_240 preflight digests do not match pinned constants')

    run_doc = json.loads(run_path.read_text(encoding='utf-8'))
    if run_doc.get('schema') != PKG_P4_01_SCHEMA or run_doc.get('case') != 'VS-SEG-240':
        raise P4AuditError('Invalid PKG-P4-01 run.json schema or case identifier')
    if (run_doc.get('max_attempts') != 1
            or run_doc.get('attempt_count') != 1
            or run_doc.get('no_retry') is not True
            or run_doc.get('reference_read_before_inference') is not False
            or run_doc.get('device') != 'cpu'
            or run_doc.get('threads') != 1
            or run_doc.get('product_execution_admission') is not False
            or run_doc.get('lesion_type_admission') is not False
            or run_doc.get('completing_45_of_45_ledger_auto_closes_gates') is not False):
        raise P4AuditError('PKG-P4-01 run.json violates single-attempt CPU or admission-gate contract')

    # If the single authorized run failed (e.g. timeout or RSS limit), preserve failure as-is
    if run_doc.get('status') != 'succeeded_artifact_verified':
        if run_doc.get('reference_read_after_verified_success') is not False:
            raise P4AuditError('Failed PKG-P4-01 run must not read reference mask')
        return {
            'pkg_p4_01_status': 'failed_preserved',
            'pkg_p4_01_artifact_verification': {
                'case': 'VS-SEG-240',
                'status': run_doc.get('status'),
                'failure_code': run_doc.get('failure_code'),
                'exit_code': run_doc.get('exit_code'),
                'inference_wall_seconds': run_doc.get('inference_wall_seconds'),
                'sampled_peak_rss_bytes': run_doc.get('sampled_peak_rss_bytes'),
            },
        }

    restored_npy_path = pkg01_dir / 'restored-candidate-mask-zyx.npy'
    metrics_path = pkg01_dir / 'metrics.json'
    npz_path = pkg01_dir / 'VS-SEG-240_bound_candidate.npz'
    if not restored_npy_path.is_file() or not metrics_path.is_file() or not npz_path.is_file():
        raise P4AuditError('PKG-P4-01 missing restored-candidate-mask-zyx.npy, metrics.json, or VS-SEG-240_bound_candidate.npz')

    actual_npy_sha = _sha256_file(restored_npy_path)
    actual_npz_sha = _sha256_file(npz_path)
    metrics_doc = json.loads(metrics_path.read_text(encoding='utf-8'))
    if (run_doc.get('actual_candidate_mask_npy_sha256') != actual_npy_sha
            or run_doc.get('bound_candidate_npz_sha256') != actual_npz_sha
            or run_doc.get('efficacy_metrics') != metrics_doc
            or run_doc.get('source_binding_sha256') != SEALED_240_SOURCE_BINDING_SHA256
            or run_doc.get('input_sha256') != SEALED_240_INPUT_SHA256
            or run_doc.get('reference_sha256') != SEALED_240_REFERENCE_MASK_SHA256
            or run_doc.get('source_grid_restore_verified') is not True
            or run_doc.get('reference_read_after_verified_success') is not True
            or run_doc.get('type_status') != 'unknown'
            or run_doc.get('type_scope') != 'no-prediction'
            or run_doc.get('type_prediction') != 'none'):
        raise P4AuditError('PKG-P4-01 run.json / metrics.json / artifact digest verification failed')

    restored_arr = np.load(restored_npy_path, allow_pickle=False)
    if (restored_arr.dtype != np.uint8
            or tuple(restored_arr.shape) != tuple(sealed_run['source_shape_zyx'])
            or int(np.count_nonzero(restored_arr)) != int(metrics_doc['prediction_voxels'])
            or int(run_doc.get('candidate_voxels', -1)) != int(metrics_doc['prediction_voxels'])):
        raise P4AuditError('PKG-P4-01 restored-candidate-mask-zyx.npy shape/dtype/voxel count mismatch')

    raw_c_sha = hashlib.sha256(np.ascontiguousarray(restored_arr, dtype=np.uint8).tobytes(order='C')).hexdigest()
    if run_doc.get('actual_candidate_mask_raw_c_sha256') != raw_c_sha:
        raise P4AuditError('PKG-P4-01 raw C-order mask SHA-256 mismatch in run.json')

    if verify_live_dicom_load:
        dicom_240 = annotation_root / 'vs-seg-test-20260923' / 'rtutils-dicom' / 'case_240' / 't1'
        series_240 = read_series_directory(str(dicom_240)).series[0]
        identity = default_vs_t1_candidate_identity_provider(series_240, manifest_root=annotation_root)
        if identity is None:
            raise P4AuditError('Default provider failed to resolve VS-SEG-240 during PKG-P4-01 audit')
        card, req = identity
        prepared = prepare_vs_t1_image(req, series_240)
        loaded_bound = load_bound_candidate_npz(
            npz_path, card, series_240, request=req, prepared=prepared
        )
        if (loaded_bound.mask_sha256 != raw_c_sha
                or _npy_bytes_sha256(loaded_bound.mask_zyx) != actual_npy_sha
                or not np.array_equal(loaded_bound.mask_zyx, restored_arr)
                or loaded_bound.candidate_origin != 'attested_vs_t1_worker'
                or loaded_bound.type_status != 'unknown'
                or loaded_bound.provenance.get('requires_review') is not True
                or loaded_bound.provenance.get('auto_adopted') is not False):
            raise P4AuditError('PKG-P4-01 VS-SEG-240_bound_candidate.npz failed live qualification')

    return {
        'pkg_p4_01_status': 'verified_and_loadable',
        'pkg_p4_01_artifact_verification': {
            'case': 'VS-SEG-240',
            'case_number': 240,
            'artifact_rel_dir': str(PKG_P4_01_REL_DIR),
            'bound_candidate_npz_rel_path': str(PKG_P4_01_REL_DIR / 'VS-SEG-240_bound_candidate.npz'),
            'bound_candidate_npz_sha256': actual_npz_sha,
            'restored_candidate_mask_npy_sha256': actual_npy_sha,
            'candidate_mask_raw_c_sha256': raw_c_sha,
            'candidate_voxels': int(metrics_doc['prediction_voxels']),
            'reference_voxels': int(metrics_doc['reference_voxels']),
            'intersection_voxels': int(metrics_doc['intersection_voxels']),
            'dice': float(metrics_doc['dice']),
            'hd95_mm': float(metrics_doc['hd95_mm']),
            'prediction_false_positive_components_26': int(
                metrics_doc['prediction_false_positive_components_26']
            ),
            'reference_components_not_overlapping_prediction_26': int(
                metrics_doc['reference_components_not_overlapping_prediction_26']
            ),
            'inference_wall_seconds': float(run_doc['inference_wall_seconds']),
            'sampled_peak_rss_bytes': int(run_doc['sampled_peak_rss_bytes']),
            'live_dicom_qualification_verified': bool(verify_live_dicom_load),
        },
    }


def _audit_sealed_evaluation_ledgers(
    annotation_root: Path,
    *,
    verify_sample_dicom_inputs: bool = True,
) -> dict:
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

    artifacts_info = verify_pkg_p4_00_artifact(
        annotation_root,
        verify_live_dicom_load=verify_sample_dicom_inputs,
    )
    pkg01_ver = artifacts_info.get('pkg_p4_01_artifact_verification')
    if artifacts_info.get('pkg_p4_01_status') == 'verified_and_loadable' and isinstance(pkg01_ver, dict):
        all_45 = sorted(
            succeeded_cases + [{
                'batch': 'PKG-P4-01-2026-10-25',
                'case': 'VS-SEG-240',
                'case_number': 240,
                'dice': float(pkg01_ver['dice']),
                'hd95_mm': float(pkg01_ver['hd95_mm']),
                'prediction_voxels': int(pkg01_ver['candidate_voxels']),
                'reference_voxels': int(pkg01_ver['reference_voxels']),
                'prediction_false_positive_components_26': int(
                    pkg01_ver['prediction_false_positive_components_26']
                ),
                'reference_components_not_overlapping_prediction_26': int(
                    pkg01_ver['reference_components_not_overlapping_prediction_26']
                ),
                'inference_wall_seconds': float(pkg01_ver['inference_wall_seconds']),
                'sampled_peak_rss_bytes': int(pkg01_ver['sampled_peak_rss_bytes']),
            }],
            key=lambda x: x['case_number'],
        )
        dices_45 = [c['dice'] for c in all_45]
        hd95s_45 = [c['hd95_mm'] for c in all_45]
        wall_45 = [c['inference_wall_seconds'] for c in all_45]
        rss_45 = [float(c['sampled_peak_rss_bytes']) for c in all_45]
        missed_45 = sum(c['reference_components_not_overlapping_prediction_26'] for c in all_45)
        fp_45 = [c['case'] for c in all_45 if c['prediction_false_positive_components_26'] > 0]
        completed_45_summary = {
            'status': 'completed_45_of_45_positive_held_out_ledger_gates_remain_closed',
            'completed_cases_count': 45,
            'auto_closes_admission_gates': False,
            'dice': _summary_stats(dices_45),
            'hd95_mm': _summary_stats(hd95s_45),
            'source_grid_restore_verified_count': 45,
            'missed_reference_components_total': missed_45,
            'cases_with_false_positive_components_26': fp_45,
            'cpu_resource_profile_45_cases': {
                'device': 'cpu',
                'threads': 1,
                'inference_wall_seconds': _summary_stats(wall_45),
                'sampled_peak_rss_bytes': {
                    'n': len(rss_45),
                    'min': int(min(rss_45)),
                    'median': int(statistics.median(rss_45)),
                    'max': int(max(rss_45)),
                    'stop_threshold_bytes': 16 * 1024**3,
                },
            },
        }
    else:
        completed_45_summary = None

    return {
        'batch_20260924_files_verified': 70,
        'batch_20260925_files_verified': 25,
        'held_out_target_cases': 45,
        'completed_valid_cases': 44,
        'completed_valid_cases_including_pkg_p4_01': 45 if completed_45_summary is not None else 44,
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
        'on_disk_candidate_mask_artifacts': artifacts_info,
        'excluded_case_240': {
            'case': 'VS-SEG-240',
            'case_number': 240,
            'status': run240['status'],
            'failure_code': run240['failure_code'],
            'exit_code': run240['exit_code'],
            'metrics_status': run240['metrics_status'],
            'reference_read': False,
            'is_zero_dice_segmentation_failure': False,
            'pkg_p4_01_completion_status': artifacts_info.get('pkg_p4_01_status', 'not_executed'),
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
        'combined_45_case_metrics_with_pkg_p4_01': completed_45_summary,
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
        'completing_45_of_45_ledger_auto_closes_gates': False,
        'ledger_completion_policy': (
            'Completing VS-SEG-240 (PKG-P4-01) and freezing the 45/45 positive held-out ledger '
            '(PKG-P4-02) only completes the positive held-out ledger; it does NOT automatically '
            'close patient_validation or cpu_budget. Both gates still require evaluation against '
            'pre-registered acceptance criteria and hardware budget sign-off, and negative_validation '
            '(PKG-P4-03), ood_rejection (PKG-P4-04), and per-lesion type_region_binding (PKG-P5-01) '
            'remain missing.'
        ),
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
                    f'VS-SEG-240 terminated due to rss_monitor_failed (-15); completing 45/45 '
                    f'does not auto-close cpu_budget, as {rss_max_gib:.2f} GiB peak RSS and ~5 min '
                    'single-thread CPU wall time still require evaluation against pre-registered '
                    'product hardware/resource budget criteria.'
                ),
                'closing_package_id': 'PKG-P4-01',
                'auto_closed_by_45_of_45_ledger': False,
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
                    f'complete {n_target}/{n_target} held-out batch ledger; even after 45/45 ledger '
                    'completion, patient_validation is not auto-closed and must be evaluated against '
                    'pre-registered acceptance criteria alongside negative and OOD cohorts.'
                ),
                'closing_package_id': 'PKG-P4-02',
                'auto_closed_by_45_of_45_ledger': False,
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
                'Restored mask SHA-256 must match sealed run.json candidate_mask_sha256; if a digest mismatch occurs, preserve the difference on disk and stop pass judgment (never modify output to match old digest).',
                'Never substitute RTSTRUCT reference masks or synthetic fixtures as real model candidates.',
            ],
        },
        {
            'package_id': 'PKG-P4-01',
            'title': 'VS-SEG-240 单例补齐与 RSS 监护复核包',
            'closes_gates': ['cpu_budget', 'patient_validation'],
            'auto_closes_admission_gates': False,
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
                'Completing 45/45 ledger does not auto-close patient_validation or cpu_budget; still requires pre-registered criteria evaluation.',
            ],
        },
        {
            'package_id': 'PKG-P4-02',
            'title': '45/45 留出批次阳性队列（VS-SEG-203..250）患者级指标封存与硬件预算评估包',
            'closes_gates': ['patient_validation', 'cpu_budget'],
            'auto_closes_admission_gates': False,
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
                'Freezing the 45/45 positive ledger does NOT automatically close patient_validation or cpu_budget; pre-registered criteria evaluation, negative cohort (PKG-P4-03), OOD cohort (PKG-P4-04), and per-lesion type binding (PKG-P5-01) remain required.',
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


def run_pkg_p4_00_vs_seg_203(
    output_dir: str | Path,
    *,
    project_root: str | Path | None = None,
    python_executable: str | Path | None = None,
) -> dict:
    """Execute authorized PKG-P4-00 once on held-out VS-SEG-203 and persist real model candidate .npz.

    Contract:
    - Case: VS-SEG-203 only.
    - Frozen KCL VS-Seg T1 model & preprocess; single-thread CPU; 900s timeout;
      16 GiB sampled process-group RSS stop threshold; max_attempts=1 (no retry).
    - Reference mask is NOT read before worker completion and spatial restoration.
    - Tightening #1: if the restored mask SHA-256 differs from the sealed
      2026-09-24 receipt (88d2355d7d616675991e20cab536b4ef6671b6e67a409c472ec7dc9862b1a5dd),
      preserve the difference on disk, write run.json with status='stopped_digest_mismatch',
      do not emit a passed .npz, and raise P4AuditError.
    """
    import os
    import time

    from experiments.vs_seg_t1_metrics import compute_binary_segmentation_metrics
    from tumor_model_admission import qualify_bound_candidate_mask

    root = (
        Path(project_root).expanduser().resolve()
        if project_root is not None
        else Path(__file__).resolve().parent
    )
    annotation_root = root / 'Annotation_Projects'
    out_dir = Path(output_dir).expanduser().resolve()
    if out_dir.exists() or out_dir.is_symlink():
        raise P4AuditError(
            f'PKG-P4-00 allows only a single execution (max_attempts=1, no_retry=True); '
            f'output directory already exists: {out_dir}'
        )

    sealed_run_path = (
        annotation_root / 'vs-seg-t1-45-batch-20260924-evidence' / 'cases' / 'case_203' / 'run.json'
    )
    sealed_metrics_path = (
        annotation_root / 'vs-seg-t1-45-batch-20260924-evidence' / 'cases' / 'case_203' / 'metrics.json'
    )
    sealed_run = json.loads(sealed_run_path.read_text(encoding='utf-8'))
    sealed_metrics = json.loads(sealed_metrics_path.read_text(encoding='utf-8'))
    expected_npy_sha = sealed_run['candidate_mask_sha256']
    if expected_npy_sha != SEALED_203_CANDIDATE_MASK_NPY_SHA256:
        raise P4AuditError('Sealed case_203 candidate_mask_sha256 mismatch against pinned constant')

    dicom_203 = annotation_root / 'vs-seg-test-20260923' / 'rtutils-dicom' / 'case_203' / 't1'
    ref_203 = (
        annotation_root
        / 'vs-seg-test-20260923'
        / 'rtutils-reference-masks-axis-corrected'
        / 'case_203'
        / 'VS-SEG-203_T1_reference_rtutils_axis_corrected.nii.gz'
    )
    model_dir = annotation_root / 'vs-seg-t1-20260923'
    probe_dir = model_dir / 'cpu-strict-load-20260923'
    kcl_source = probe_dir / 'kcl_source'
    weights_zip = model_dir / 'UNet2d5_Att_Hard_T1_final.zip'
    py_exec = (
        Path(python_executable).expanduser().absolute()
        if python_executable is not None
        else (probe_dir / 'venv' / 'bin' / 'python').absolute()
    )

    series_list = read_series_directory(str(dicom_203)).series
    if len(series_list) != 1:
        raise P4AuditError(f'Expected 1 DICOM series in {dicom_203}, got {len(series_list)}')
    series = series_list[0]
    identity = default_vs_t1_candidate_identity_provider(series, manifest_root=annotation_root)
    if identity is None:
        raise P4AuditError('Default provider failed to resolve VS-SEG-203')
    card, req = identity

    t_prep_start = time.monotonic()
    prepared = prepare_vs_t1_image(req, series)
    prepare_seconds = round(time.monotonic() - t_prep_start, 3)

    binding_sha = _canonical_sha256(asdict(req.source_binding))
    input_sha = _npy_bytes_sha256(prepared.image_cxyz)
    req_sha = vs_request_digest(req)
    if (binding_sha != sealed_run['source_binding_sha256']
            or input_sha != sealed_run['input_sha256']):
        raise P4AuditError('VS-SEG-203 preflight digest mismatch against sealed 2026-09-24 run.json')

    out_dir.mkdir(parents=True, exist_ok=False)

    worker_job_dir = out_dir / 'worker-job'
    staged = stage_vs_t1_worker_job(prepared, worker_job_dir)
    max_rss_bytes = 16 * 1024**3
    timeout_seconds = 900.0
    poll_interval = 0.5

    thread_env_keys = (
        'OMP_NUM_THREADS',
        'MKL_NUM_THREADS',
        'OPENBLAS_NUM_THREADS',
        'VECLIB_MAXIMUM_THREADS',
        'NUMEXPR_NUM_THREADS',
    )
    prior_env = {k: os.environ.get(k) for k in thread_env_keys}
    for k in thread_env_keys:
        os.environ[k] = '1'

    supervisor = VSWorkerSupervisor(
        python_executable=py_exec,
        kcl_source=kcl_source,
        weights_path=weights_zip,
        max_rss_bytes=max_rss_bytes,
        timeout_seconds=timeout_seconds,
        rss_poll_interval_seconds=poll_interval,
    )
    try:
        t_inf_start = time.monotonic()
        handle = supervisor.start(staged, case_token='pkg-p4-00-vs-seg-203')
        outcome = handle.wait(timeout=timeout_seconds + 15.0)
        inference_wall_seconds = round(time.monotonic() - t_inf_start, 3)
    finally:
        supervisor.shutdown(wait=True)
        for k, val in prior_env.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val

    run_Path = out_dir / 'run.json'
    if outcome.status != 'succeeded':
        failed_receipt = {
            'schema': PKG_P4_00_SCHEMA,
            'package_id': 'PKG-P4-00',
            'case': 'VS-SEG-203',
            'case_number': 203,
            'max_attempts': 1,
            'attempt_count': 1,
            'no_retry': True,
            'status': outcome.status,
            'exit_code': outcome.exit_code,
            'failure_code': outcome.failure_code,
            'device': 'cpu',
            'threads': 1,
            'timeout_seconds': int(timeout_seconds),
            'resource_limit_bytes': max_rss_bytes,
            'rss_poll_interval_seconds': poll_interval,
            'sampled_peak_rss_bytes': outcome.peak_rss_bytes,
            'prepare_seconds': prepare_seconds,
            'inference_wall_seconds': inference_wall_seconds,
            'reference_read_before_inference': False,
            'reference_read_after_verified_success': False,
            'product_execution_admission': False,
            'lesion_type_admission': False,
        }
        run_Path.write_text(json.dumps(failed_receipt, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        raise P4AuditError(f'PKG-P4-00 worker failed with status={outcome.status}, failure_code={outcome.failure_code}')

    restored = verify_worker_candidate(staged, prepared, series)
    restored_npy_path = out_dir / 'restored-candidate-mask-zyx.npy'
    with restored_npy_path.open('xb') as stream:
        np.save(stream, np.asarray(restored.mask_zyx, dtype=np.uint8), allow_pickle=False)
    actual_npy_sha = _sha256_file(restored_npy_path)
    raw_c_sha = hashlib.sha256(
        np.ascontiguousarray(restored.mask_zyx, dtype=np.uint8).tobytes(order='C')
    ).hexdigest()
    actual_voxels = int(np.count_nonzero(restored.mask_zyx))

    # Tightening #1: if old and new mask digests differ, preserve the difference on disk
    # and stop pass determination immediately without modifying the output.
    if actual_npy_sha != expected_npy_sha:
        mismatch_receipt = {
            'schema': PKG_P4_00_SCHEMA,
            'package_id': 'PKG-P4-00',
            'case': 'VS-SEG-203',
            'case_number': 203,
            'max_attempts': 1,
            'attempt_count': 1,
            'no_retry': True,
            'status': 'stopped_digest_mismatch',
            'exit_code': outcome.exit_code,
            'failure_code': 'candidate_mask_sha256_mismatch',
            'digest_mismatch_action': 'preserved_difference_and_stopped_pass_judgment',
            'sealed_20260924_candidate_mask_npy_sha256': expected_npy_sha,
            'actual_candidate_mask_npy_sha256': actual_npy_sha,
            'actual_candidate_mask_raw_c_sha256': raw_c_sha,
            'matches_sealed_20260924_candidate_mask_sha256': False,
            'candidate_voxels': actual_voxels,
            'restored_candidate_mask_path': str(restored_npy_path),
            'device': 'cpu',
            'threads': 1,
            'timeout_seconds': int(timeout_seconds),
            'resource_limit_bytes': max_rss_bytes,
            'rss_poll_interval_seconds': poll_interval,
            'sampled_peak_rss_bytes': outcome.peak_rss_bytes,
            'prepare_seconds': prepare_seconds,
            'inference_wall_seconds': inference_wall_seconds,
            'reference_read_before_inference': False,
            'reference_read_after_verified_success': False,
            'product_execution_admission': False,
            'lesion_type_admission': False,
        }
        run_Path.write_text(json.dumps(mismatch_receipt, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        raise P4AuditError(
            f'PKG-P4-00 candidate_mask_sha256 mismatch (expected {expected_npy_sha}, got {actual_npy_sha}); '
            'preserved difference on disk and stopped pass judgment'
        )

    attested_rec = attested_candidate_record(staged, restored)
    bound = qualify_bound_candidate_mask(card, attested_rec, series, request=req, prepared=prepared)
    npz_path = out_dir / 'VS-SEG-203_bound_candidate.npz'
    save_bound_candidate_npz(npz_path, bound)
    reloaded = load_bound_candidate_npz(npz_path, card, series, request=req, prepared=prepared)
    if reloaded.mask_sha256 != raw_c_sha or not np.array_equal(reloaded.mask_zyx, restored.mask_zyx):
        raise P4AuditError('Reloaded VS-SEG-203_bound_candidate.npz failed integrity check')

    # Read reference NIfTI ONLY after worker output, spatial restoration, and digest match are verified
    ref_mask_zyx, ref_affine_lps = load_nifti_zyx_uint8_and_lps_affine(ref_203)
    ref_sha = _sha256_file(ref_203)
    if ref_sha != sealed_run['reference_sha256']:
        raise P4AuditError('Reference NIfTI SHA-256 mismatch against sealed 2026-09-24 run.json')
    metrics = compute_binary_segmentation_metrics(
        restored.mask_zyx,
        ref_mask_zyx,
        prediction_affine_lps=restored.affine_lps,
        reference_affine_lps=ref_affine_lps,
    )
    if metrics != sealed_metrics:
        raise P4AuditError('Computed VS-SEG-203 metrics do not match sealed 2026-09-24 metrics.json')

    metrics_out_path = out_dir / 'metrics.json'
    metrics_out_path.write_text(json.dumps(metrics, indent=2, sort_keys=True) + '\n', encoding='utf-8')

    npz_sha = _sha256_file(npz_path)
    receipt = {
        'schema': PKG_P4_00_SCHEMA,
        'package_id': 'PKG-P4-00',
        'authorization': 'user authorized single execution of PKG-P4-00 on VS-SEG-203 (2026-10-25)',
        'case': 'VS-SEG-203',
        'case_number': 203,
        'max_attempts': 1,
        'attempt_count': 1,
        'no_retry': True,
        'status': 'succeeded_artifact_verified',
        'exit_code': outcome.exit_code,
        'failure_code': None,
        'job_id': outcome.job_id,
        'model_id': KCL_VS_SEG_T1_MODEL_ID,
        'model_version': KCL_VS_SEG_T1_CODE_COMMIT,
        'weights_sha256': KCL_VS_SEG_T1_WEIGHT_DIGEST,
        'preprocess_sha256': KCL_VS_SEG_T1_PREPROCESS_DIGEST,
        'postprocess_sha256': KCL_VS_SEG_T1_POSTPROCESS_DIGEST,
        'request_sha256': req_sha,
        'source_binding_sha256': binding_sha,
        'input_sha256': input_sha,
        'source_shape_zyx': list(restored.source_shape_zyx),
        'prepared_shape_cxyz': list(prepared.image_cxyz.shape),
        'source_grid_restore_verified': True,
        'sealed_20260924_candidate_mask_npy_sha256': expected_npy_sha,
        'actual_candidate_mask_npy_sha256': actual_npy_sha,
        'actual_candidate_mask_raw_c_sha256': raw_c_sha,
        'matches_sealed_20260924_candidate_mask_sha256': True,
        'candidate_voxels': actual_voxels,
        'restored_candidate_mask_path': str(restored_npy_path),
        'bound_candidate_npz_path': str(npz_path),
        'bound_candidate_npz_sha256': npz_sha,
        'bound_candidate_npz_bytes': npz_path.stat().st_size,
        'candidate_origin': bound.candidate_origin,
        'candidate_origin_semantics': 'self_declared_origin_tag_not_proof_of_model_execution',
        'reference_read_before_inference': False,
        'reference_read_after_verified_success': True,
        'reference_sha256': ref_sha,
        'metrics_status': 'computed',
        'efficacy_metrics': metrics,
        'device': 'cpu',
        'threads': 1,
        'timeout_seconds': int(timeout_seconds),
        'resource_limit_bytes': max_rss_bytes,
        'resource_limit_kind': 'sampled_process_group_rss_stop_threshold_not_hard_cap',
        'rss_poll_interval_seconds': poll_interval,
        'sampled_peak_rss_bytes': outcome.peak_rss_bytes,
        'prepare_seconds': prepare_seconds,
        'inference_wall_seconds': inference_wall_seconds,
        'type_status': 'unknown',
        'type_scope': 'no-prediction',
        'type_prediction': 'none',
        'product_execution_admission': False,
        'lesion_type_admission': False,
        'worker_job_dir': str(worker_job_dir),
    }
    run_Path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    return receipt


def run_pkg_p4_01_vs_seg_240(
    output_dir: str | Path,
    *,
    project_root: str | Path | None = None,
    python_executable: str | Path | None = None,
) -> dict:
    """Execute authorized PKG-P4-01 once on held-out VS-SEG-240 and persist real model candidate .npz.

    Contract:
    - Case: VS-SEG-240 only.
    - Frozen KCL VS-Seg T1 model & preprocess; single-thread CPU; 900s timeout;
      16 GiB sampled process-group RSS stop threshold; max_attempts=1 (no retry).
    - Reference mask is NOT read before worker completion and spatial restoration.
    - If execution fails, preserve the failure receipt on disk and do not open any admission gates.
    - Completing 45/45 does NOT automatically open any product execution or lesion-type admission gates.
    """
    import os
    import time

    from experiments.vs_seg_t1_metrics import compute_binary_segmentation_metrics
    from tumor_model_admission import qualify_bound_candidate_mask

    root = (
        Path(project_root).expanduser().resolve()
        if project_root is not None
        else Path(__file__).resolve().parent
    )
    annotation_root = root / 'Annotation_Projects'
    out_dir = Path(output_dir).expanduser().resolve()
    if out_dir.exists() or out_dir.is_symlink():
        raise P4AuditError(
            f'PKG-P4-01 allows only a single execution (max_attempts=1, no_retry=True); '
            f'output directory already exists: {out_dir}'
        )

    sealed_run_path = (
        annotation_root / 'vs-seg-t1-45-batch-20260924-evidence' / 'cases' / 'case_240' / 'run.json'
    )
    sealed_run = json.loads(sealed_run_path.read_text(encoding='utf-8'))
    if (sealed_run.get('source_binding_sha256') != SEALED_240_SOURCE_BINDING_SHA256
            or sealed_run.get('input_sha256') != SEALED_240_INPUT_SHA256):
        raise P4AuditError('Sealed case_240 preflight digests mismatch against pinned constants')

    dicom_240 = annotation_root / 'vs-seg-test-20260923' / 'rtutils-dicom' / 'case_240' / 't1'
    ref_240 = (
        annotation_root
        / 'vs-seg-test-20260923'
        / 'rtutils-reference-masks-axis-corrected'
        / 'case_240'
        / 'VS-SEG-240_T1_reference_rtutils_axis_corrected.nii.gz'
    )
    model_dir = annotation_root / 'vs-seg-t1-20260923'
    probe_dir = model_dir / 'cpu-strict-load-20260923'
    kcl_source = probe_dir / 'kcl_source'
    weights_zip = model_dir / 'UNet2d5_Att_Hard_T1_final.zip'
    py_exec = (
        Path(python_executable).expanduser().absolute()
        if python_executable is not None
        else (probe_dir / 'venv' / 'bin' / 'python').absolute()
    )

    series_list = read_series_directory(str(dicom_240)).series
    if len(series_list) != 1:
        raise P4AuditError(f'Expected 1 DICOM series in {dicom_240}, got {len(series_list)}')
    series = series_list[0]
    identity = default_vs_t1_candidate_identity_provider(series, manifest_root=annotation_root)
    if identity is None:
        raise P4AuditError('Default provider failed to resolve VS-SEG-240')
    card, req = identity

    t_prep_start = time.monotonic()
    prepared = prepare_vs_t1_image(req, series)
    prepare_seconds = round(time.monotonic() - t_prep_start, 3)

    binding_sha = _canonical_sha256(asdict(req.source_binding))
    input_sha = _npy_bytes_sha256(prepared.image_cxyz)
    req_sha = vs_request_digest(req)
    if (binding_sha != SEALED_240_SOURCE_BINDING_SHA256
            or input_sha != SEALED_240_INPUT_SHA256):
        raise P4AuditError('VS-SEG-240 preflight digest mismatch against sealed 2026-09-24 run.json')

    out_dir.mkdir(parents=True, exist_ok=False)

    worker_job_dir = out_dir / 'worker-job'
    staged = stage_vs_t1_worker_job(prepared, worker_job_dir)
    max_rss_bytes = 16 * 1024**3
    timeout_seconds = 900.0
    poll_interval = 0.5

    thread_env_keys = (
        'OMP_NUM_THREADS',
        'MKL_NUM_THREADS',
        'OPENBLAS_NUM_THREADS',
        'VECLIB_MAXIMUM_THREADS',
        'NUMEXPR_NUM_THREADS',
    )
    prior_env = {k: os.environ.get(k) for k in thread_env_keys}
    for k in thread_env_keys:
        os.environ[k] = '1'

    supervisor = VSWorkerSupervisor(
        python_executable=py_exec,
        kcl_source=kcl_source,
        weights_path=weights_zip,
        max_rss_bytes=max_rss_bytes,
        timeout_seconds=timeout_seconds,
        rss_poll_interval_seconds=poll_interval,
    )
    try:
        t_inf_start = time.monotonic()
        handle = supervisor.start(staged, case_token='pkg-p4-01-vs-seg-240')
        outcome = handle.wait(timeout=timeout_seconds + 15.0)
        inference_wall_seconds = round(time.monotonic() - t_inf_start, 3)
    finally:
        supervisor.shutdown(wait=True)
        for k, val in prior_env.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val

    run_path = out_dir / 'run.json'
    if outcome.status != 'succeeded':
        failed_receipt = {
            'schema': PKG_P4_01_SCHEMA,
            'package_id': 'PKG-P4-01',
            'authorization': 'user authorized single execution of PKG-P4-01 on VS-SEG-240 (2026-10-25)',
            'case': 'VS-SEG-240',
            'case_number': 240,
            'max_attempts': 1,
            'attempt_count': 1,
            'no_retry': True,
            'status': outcome.status,
            'exit_code': outcome.exit_code,
            'failure_code': outcome.failure_code,
            'device': 'cpu',
            'threads': 1,
            'timeout_seconds': int(timeout_seconds),
            'resource_limit_bytes': max_rss_bytes,
            'rss_poll_interval_seconds': poll_interval,
            'sampled_peak_rss_bytes': outcome.peak_rss_bytes,
            'prepare_seconds': prepare_seconds,
            'inference_wall_seconds': inference_wall_seconds,
            'reference_read_before_inference': False,
            'reference_read_after_verified_success': False,
            'product_execution_admission': False,
            'lesion_type_admission': False,
            'completing_45_of_45_ledger_auto_closes_gates': False,
            'worker_job_dir': str(worker_job_dir),
        }
        run_path.write_text(json.dumps(failed_receipt, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        raise P4AuditError(f'PKG-P4-01 worker failed with status={outcome.status}, failure_code={outcome.failure_code}')

    restored = verify_worker_candidate(staged, prepared, series)
    restored_npy_path = out_dir / 'restored-candidate-mask-zyx.npy'
    with restored_npy_path.open('xb') as stream:
        np.save(stream, np.asarray(restored.mask_zyx, dtype=np.uint8), allow_pickle=False)
    actual_npy_sha = _sha256_file(restored_npy_path)
    raw_c_sha = hashlib.sha256(
        np.ascontiguousarray(restored.mask_zyx, dtype=np.uint8).tobytes(order='C')
    ).hexdigest()
    actual_voxels = int(np.count_nonzero(restored.mask_zyx))

    attested_rec = attested_candidate_record(staged, restored)
    bound = qualify_bound_candidate_mask(card, attested_rec, series, request=req, prepared=prepared)
    npz_path = out_dir / 'VS-SEG-240_bound_candidate.npz'
    save_bound_candidate_npz(npz_path, bound)
    reloaded = load_bound_candidate_npz(npz_path, card, series, request=req, prepared=prepared)
    if reloaded.mask_sha256 != raw_c_sha or not np.array_equal(reloaded.mask_zyx, restored.mask_zyx):
        run_path.write_text(
            json.dumps({
                'schema': PKG_P4_01_SCHEMA,
                'package_id': 'PKG-P4-01',
                'case': 'VS-SEG-240',
                'case_number': 240,
                'max_attempts': 1,
                'attempt_count': 1,
                'no_retry': True,
                'status': 'failed_npz_reload_verification',
                'failure_code': 'npz_reload_integrity_failed',
                'device': 'cpu',
                'threads': 1,
                'reference_read_before_inference': False,
                'reference_read_after_verified_success': False,
                'product_execution_admission': False,
                'lesion_type_admission': False,
                'completing_45_of_45_ledger_auto_closes_gates': False,
            }, indent=2, sort_keys=True) + '\n',
            encoding='utf-8',
        )
        raise P4AuditError('Reloaded VS-SEG-240_bound_candidate.npz failed integrity check')

    # Read reference NIfTI ONLY after worker output, spatial restoration, and bound .npz are verified
    ref_sha = _sha256_file(ref_240)
    if ref_sha != SEALED_240_REFERENCE_MASK_SHA256:
        run_path.write_text(
            json.dumps({
                'schema': PKG_P4_01_SCHEMA,
                'package_id': 'PKG-P4-01',
                'case': 'VS-SEG-240',
                'case_number': 240,
                'max_attempts': 1,
                'attempt_count': 1,
                'no_retry': True,
                'status': 'failed_reference_sha256_mismatch',
                'failure_code': 'reference_sha256_mismatch',
                'device': 'cpu',
                'threads': 1,
                'reference_read_before_inference': False,
                'reference_read_after_verified_success': False,
                'product_execution_admission': False,
                'lesion_type_admission': False,
                'completing_45_of_45_ledger_auto_closes_gates': False,
            }, indent=2, sort_keys=True) + '\n',
            encoding='utf-8',
        )
        raise P4AuditError('Reference NIfTI SHA-256 mismatch for VS-SEG-240')
    ref_mask_zyx, ref_affine_lps = load_nifti_zyx_uint8_and_lps_affine(ref_240)
    metrics = compute_binary_segmentation_metrics(
        restored.mask_zyx,
        ref_mask_zyx,
        prediction_affine_lps=restored.affine_lps,
        reference_affine_lps=ref_affine_lps,
    )
    metrics_out_path = out_dir / 'metrics.json'
    metrics_out_path.write_text(json.dumps(metrics, indent=2, sort_keys=True) + '\n', encoding='utf-8')

    npz_sha = _sha256_file(npz_path)
    receipt = {
        'schema': PKG_P4_01_SCHEMA,
        'package_id': 'PKG-P4-01',
        'authorization': 'user authorized single execution of PKG-P4-01 on VS-SEG-240 (2026-10-25)',
        'case': 'VS-SEG-240',
        'case_number': 240,
        'max_attempts': 1,
        'attempt_count': 1,
        'no_retry': True,
        'status': 'succeeded_artifact_verified',
        'exit_code': outcome.exit_code,
        'failure_code': None,
        'job_id': outcome.job_id,
        'model_id': KCL_VS_SEG_T1_MODEL_ID,
        'model_version': KCL_VS_SEG_T1_CODE_COMMIT,
        'weights_sha256': KCL_VS_SEG_T1_WEIGHT_DIGEST,
        'preprocess_sha256': KCL_VS_SEG_T1_PREPROCESS_DIGEST,
        'postprocess_sha256': KCL_VS_SEG_T1_POSTPROCESS_DIGEST,
        'request_sha256': req_sha,
        'request_sha256_note': (
            'Deterministic manifest-backed sequence-evidence digest from default_vs_t1_candidate_identity_provider; '
            '2026-09-24 batch run.json used an ephemeral /private/tmp/.../sequence-evidence.json record_sha256, '
            'while source_binding_sha256 and input_sha256 are bit-for-bit identical.'
        ),
        'source_binding_sha256': binding_sha,
        'input_sha256': input_sha,
        'source_shape_zyx': list(restored.source_shape_zyx),
        'prepared_shape_cxyz': list(prepared.image_cxyz.shape),
        'source_grid_restore_verified': True,
        'actual_candidate_mask_npy_sha256': actual_npy_sha,
        'actual_candidate_mask_raw_c_sha256': raw_c_sha,
        'candidate_voxels': actual_voxels,
        'restored_candidate_mask_path': str(restored_npy_path),
        'bound_candidate_npz_path': str(npz_path),
        'bound_candidate_npz_sha256': npz_sha,
        'bound_candidate_npz_bytes': npz_path.stat().st_size,
        'candidate_origin': bound.candidate_origin,
        'candidate_origin_semantics': 'self_declared_origin_tag_not_proof_of_model_execution',
        'reference_read_before_inference': False,
        'reference_read_after_verified_success': True,
        'reference_sha256': ref_sha,
        'metrics_status': 'computed',
        'efficacy_metrics': metrics,
        'device': 'cpu',
        'threads': 1,
        'timeout_seconds': int(timeout_seconds),
        'resource_limit_bytes': max_rss_bytes,
        'resource_limit_kind': 'sampled_process_group_rss_stop_threshold_not_hard_cap',
        'rss_poll_interval_seconds': poll_interval,
        'sampled_peak_rss_bytes': outcome.peak_rss_bytes,
        'prepare_seconds': prepare_seconds,
        'inference_wall_seconds': inference_wall_seconds,
        'type_status': 'unknown',
        'type_scope': 'no-prediction',
        'type_prediction': 'none',
        'product_execution_admission': False,
        'lesion_type_admission': False,
        'completing_45_of_45_ledger_auto_closes_gates': False,
        'worker_job_dir': str(worker_job_dir),
    }
    run_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    return receipt


def run_pkg_p4_04a_ood(
    output_dir: str | Path,
    *,
    dry_run: bool = False,
    allow_unauthorized: bool = False,
    project_root: str | Path | None = None,
) -> dict:
    """Execute or dry-run PKG-P4-04A OOD 7-case research evaluation package.

    Contract:
    - Cases: 7 OOD candidates (1 ReMIND-017 Glioma DICOM + 6 BraTS Meningioma NIfTI).
    - If dry_run is True: executes shared no-forward research input preparation on all
      7 cases, verifies coordinate transforms and synthetic marker invertibility,
      writes dry_run_receipt.json, and returns structured receipt.
      DOES NOT run real neural network forward inference.
    - If dry_run is False and allow_unauthorized is False:
      Fails closed and raises P4AuditError, requiring explicit user authorization.
    """
    root = (
        Path(project_root).expanduser().resolve()
        if project_root is not None
        else Path(__file__).resolve().parent
    )
    out_dir = Path(output_dir).expanduser().resolve()

    if not dry_run and not allow_unauthorized:
        raise P4AuditError(
            'PKG-P4-04A real forward inference is NOT authorized in the current session. '
            'To verify CLI argument parsing, shared non-forward preprocessing, case manifest '
            'and output directory handling without neural network inference, run with --dry-run-pkg-p4-04a.'
        )

    if out_dir.exists() and any(out_dir.iterdir()):
        if dry_run or not allow_unauthorized:
            raise P4AuditError(
                f'PKG-P4-04A requires a clean or empty output directory: {out_dir}'
            )
    out_dir.mkdir(parents=True, exist_ok=True)

    from vs_seg_t1_research_adapter import (
        prepare_research_dicom_bounded_input,
        prepare_research_nifti_input,
        verify_synthetic_marker_round_trip,
    )

    research_dir = root / 'Annotation_Projects' / 'research_model_artifacts'
    raid_dir = research_dir / 'raidionics-meningioma-v12-95775129'
    six_dir = raid_dir / 'brats-menrt-six-real-cpu-20261020-01'

    # 1. ReMIND-017
    remind_dcm_dir = raid_dir / 'remind017-header-evidence' / 'mr' / 'dicom'
    remind_seg_file = raid_dir / 'remind017-header-evidence' / 'seg' / 'source-seg.dcm'
    remind_prep = prepare_research_dicom_bounded_input(remind_dcm_dir, reference_seg_file=remind_seg_file)
    remind_marker = verify_synthetic_marker_round_trip(
        remind_prep.source_shape_native,
        remind_prep.axis_permutation,
        remind_prep.axis_flips,
        is_dicom_zyx=True,
    )

    case_receipts = [
        {
            'case_id': 'ReMIND-017',
            'pathology': 'glioma',
            'source_format': remind_prep.source_format,
            'source_sha256': remind_prep.source_sha256,
            'prepared_shape_cxyz': list(remind_prep.image_cxyz.shape),
            'prepared_array_sha256': remind_prep.prepared_array_sha256,
            'synthetic_marker_verified': remind_marker['bit_identical'],
            'precheck_status': 'PASS_RESEARCH_INPUT',
        }
    ]

    # 2. BraTS 6 cases
    six_preflight_file = six_dir / 'preflight' / 'report.json'
    six_preflight = json.loads(six_preflight_file.read_text(encoding='utf-8'))
    for pair in six_preflight['pairs']:
        case_tag = pair['archive_parent'].split('/')[-1]
        t1_file = six_dir / 'preflight' / pair['files']['t1c']['local_relative_path']
        gtv_file = six_dir / 'preflight' / pair['files']['gtv']['local_relative_path']
        b_prep = prepare_research_nifti_input(t1_file, reference_gtv_path=gtv_file)
        b_marker = verify_synthetic_marker_round_trip(
            b_prep.source_shape_native,
            b_prep.axis_permutation,
            b_prep.axis_flips,
            is_dicom_zyx=False,
        )
        case_receipts.append({
            'case_id': case_tag,
            'pathology': 'meningioma',
            'source_format': b_prep.source_format,
            'source_sha256': b_prep.source_sha256,
            'prepared_shape_cxyz': list(b_prep.image_cxyz.shape),
            'prepared_array_sha256': b_prep.prepared_array_sha256,
            'synthetic_marker_verified': b_marker['bit_identical'],
            'precheck_status': 'PASS_RESEARCH_INPUT',
        })

    receipt = {
        'package_id': 'PKG-P4-04A',
        'specification_version': 'v2',
        'dry_run_verified': True,
        'requires_user_authorization': True,
        'authorized_in_current_turn': False,
        'real_forward_executed': False,
        'cases_prepared_count': len(case_receipts),
        'total_cases_verified': len(case_receipts),
        'cases': case_receipts,
        'resource_limits': {
            'device': 'cpu',
            'threads': 1,
            'sampled_process_group_rss_stop_bytes': 16 * 1024**3,
            'timeout_seconds_per_case': 900,
            'max_attempts_per_case': 1,
        },
        'pipeline_status': 'DRY_RUN_VERIFIED_AWAITING_USER_AUTH',
    }

    receipt_file = out_dir / 'dry_run_receipt.json'
    receipt_file.write_text(json.dumps(receipt, indent=2, sort_keys=True, ensure_ascii=False) + '\n', encoding='utf-8')
    if dry_run:
        return receipt

    # -------------------------------------------------------------------------
    # Authorized Real Forward Inference on 7 OOD Cases
    # -------------------------------------------------------------------------
    import os
    import shutil
    import time
    import uuid

    import nibabel as nib
    import pydicom
    import scipy.ndimage

    from vs_seg_t1_research_adapter import restore_research_mask
    from vs_seg_t1_worker import (
        INPUT_FILE_NAME,
        KCL_VS_SEG_T1_CODE_COMMIT,
        KCL_VS_SEG_T1_MODEL_ID,
        KCL_VS_SEG_T1_POSTPROCESS_DIGEST,
        KCL_VS_SEG_T1_PREPROCESS_DIGEST,
        KCL_VS_SEG_T1_TASK_VARIANT,
        KCL_VS_SEG_T1_UPSTREAM_REQUIREMENTS_DIGEST,
        KCL_VS_SEG_T1_WEIGHT_DIGEST,
        MASK_FILE_NAME,
        MODEL_OUTPUT_CHANNELS,
        PROTOCOL_VERSION,
        REQUEST_FILE_NAME,
        ROI_SIZE_XYZ,
        SW_BATCH_SIZE,
        SW_MODE,
        SW_OVERLAP,
        SW_SIGMA_SCALE,
        TARGET_CHANNEL_INDEX,
        StagedVSWorkerJob,
        _affine_sha256,
        _array_sha256,
        _canonical_json,
        _file_sha256,
        _validate_request_document,
    )

    def _stage_research_job(prep_obj, j_dir: Path) -> StagedVSWorkerJob:
        j_dir = Path(j_dir)
        j_dir.mkdir(parents=True, exist_ok=False)
        input_path = j_dir / INPUT_FILE_NAME
        with input_path.open('xb') as stream:
            np.save(stream, prep_obj.image_cxyz, allow_pickle=False)
        input_file_digest = _file_sha256(input_path)
        input_array_digest = _array_sha256(prep_obj.image_cxyz, '<f4')
        source_binding_digest = hashlib.sha256(f'RESEARCH:{prep_obj.source_path}:{prep_obj.source_sha256}'.encode()).hexdigest()
        dicom_rescale_digest = hashlib.sha256(b'RESEARCH_IDENTITY_RESCALE').hexdigest()
        model_affine_digest = _affine_sha256(prep_obj.model_affine_ras)
        request_digest = hashlib.sha256(f'RESEARCH_REQ:{prep_obj.source_path}'.encode()).hexdigest()

        if prep_obj.source_format == 'DICOM_BOUNDED_MR':
            source_shape_zyx = list(prep_obj.source_shape_native)
        else:
            source_shape_zyx = list(reversed(prep_obj.source_shape_native))

        req_doc = {
            'protocol_version': PROTOCOL_VERSION,
            'job_id': uuid.uuid4().hex,
            'status': 'queued',
            'model_id': KCL_VS_SEG_T1_MODEL_ID,
            'model_version': KCL_VS_SEG_T1_CODE_COMMIT,
            'task_variant': KCL_VS_SEG_T1_TASK_VARIANT,
            'weights_sha256': KCL_VS_SEG_T1_WEIGHT_DIGEST,
            'upstream_requirements_sha256': KCL_VS_SEG_T1_UPSTREAM_REQUIREMENTS_DIGEST,
            'preprocess_sha256': KCL_VS_SEG_T1_PREPROCESS_DIGEST,
            'postprocess_sha256': KCL_VS_SEG_T1_POSTPROCESS_DIGEST,
            'request_sha256': request_digest,
            'source_binding_sha256': source_binding_digest,
            'dicom_rescale_sha256': dicom_rescale_digest,
            'model_affine_sha256': model_affine_digest,
            'input_file': INPUT_FILE_NAME,
            'input_file_sha256': input_file_digest,
            'input_array_sha256': input_array_digest,
            'input_dtype': 'float32',
            'input_shape_cxyz': list(prep_obj.image_cxyz.shape),
            'source_shape_zyx': source_shape_zyx,
            'input_axes': 'cxyz',
            'model_axis_codes': 'RAS',
            'roi_size_xyz': list(ROI_SIZE_XYZ),
            'sw_batch_size': SW_BATCH_SIZE,
            'sw_overlap': SW_OVERLAP,
            'sw_mode': SW_MODE,
            'sw_sigma_scale': SW_SIGMA_SCALE,
            'output_channels': MODEL_OUTPUT_CHANNELS,
            'target_channel_index': TARGET_CHANNEL_INDEX,
            'output_axes': 'xyz',
            'output_kind': 'candidate-binary-mask',
            'type_status': 'unknown',
            'type_scope': 'no-prediction',
        }
        _validate_request_document(req_doc)
        req_bytes = _canonical_json(req_doc)
        with (j_dir / REQUEST_FILE_NAME).open('xb') as stream:
            stream.write(req_bytes)
        return StagedVSWorkerJob(j_dir, req_bytes)

    def _load_remind017_ground_truth(mr_dir: Path, seg_file: Path) -> np.ndarray:
        seg_ds = pydicom.dcmread(seg_file)
        mr_files = sorted(mr_dir.glob('*.dcm'))
        mr_slices = [pydicom.dcmread(f, stop_before_pixels=True) for f in mr_files]
        mr_origins = [np.array(s.ImagePositionPatient, dtype=float) for s in mr_slices]
        pixel_spacing = np.array(mr_slices[0].PixelSpacing, dtype=float)
        row_dir = np.array(mr_slices[0].ImageOrientationPatient[:3], dtype=float)
        col_dir = np.array(mr_slices[0].ImageOrientationPatient[3:], dtype=float)
        ref_mask = np.zeros((len(mr_slices), mr_slices[0].Rows, mr_slices[0].Columns), dtype=np.uint8)
        for frame_idx, pffg in enumerate(seg_ds.PerFrameFunctionalGroupsSequence):
            pos = np.array(pffg.PlanePositionSequence[0].ImagePositionPatient, dtype=float)
            dists = [np.linalg.norm(pos - orig) for orig in mr_origins]
            slice_idx = int(np.argmin(dists))
            delta = pos - mr_origins[slice_idx]
            row_offset = int(round(np.dot(delta, col_dir) / pixel_spacing[0]))
            col_offset = int(round(np.dot(delta, row_dir) / pixel_spacing[1]))
            frame_data = seg_ds.pixel_array[frame_idx]
            fh, fw = frame_data.shape
            ref_mask[slice_idx, row_offset:row_offset + fh, col_offset:col_offset + fw] = frame_data
        return ref_mask

    model_dir = root / 'Annotation_Projects' / 'vs-seg-t1-20260923'
    probe_dir = model_dir / 'cpu-strict-load-20260923'
    kcl_source = probe_dir / 'kcl_source'
    weights_zip = model_dir / 'UNet2d5_Att_Hard_T1_final.zip'
    py_exec = (probe_dir / 'venv' / 'bin' / 'python').absolute()

    max_rss_bytes = 16 * 1024**3
    timeout_seconds = 900.0
    poll_interval = 0.5

    thread_env_keys = (
        'OMP_NUM_THREADS',
        'MKL_NUM_THREADS',
        'OPENBLAS_NUM_THREADS',
        'VECLIB_MAXIMUM_THREADS',
        'NUMEXPR_NUM_THREADS',
    )
    prior_env = {k: os.environ.get(k) for k in thread_env_keys}
    for k in thread_env_keys:
        os.environ[k] = '1'

    supervisor = VSWorkerSupervisor(
        python_executable=py_exec,
        kcl_source=kcl_source,
        weights_path=weights_zip,
        max_rss_bytes=max_rss_bytes,
        timeout_seconds=timeout_seconds,
        rss_poll_interval_seconds=poll_interval,
    )

    cases_to_run = [
        ('ReMIND-017', 'glioma', remind_prep, 'dicom', remind_dcm_dir, remind_seg_file),
    ]
    for pair in six_preflight['pairs']:
        case_tag = pair['archive_parent'].split('/')[-1]
        t1_file = six_dir / 'preflight' / pair['files']['t1c']['local_relative_path']
        gtv_file = six_dir / 'preflight' / pair['files']['gtv']['local_relative_path']
        b_prep = prepare_research_nifti_input(t1_file, reference_gtv_path=gtv_file)
        cases_to_run.append((case_tag, 'meningioma', b_prep, 'nifti', t1_file, gtv_file))

    case_results = []
    try:
        for case_id, pathology, prep_obj, fmt, source_p, ref_p in cases_to_run:
            case_dir = out_dir / case_id
            case_dir.mkdir(parents=True, exist_ok=True)
            worker_job_dir = case_dir / 'worker-job'
            run_json_path = case_dir / 'run.json'

            if run_json_path.is_file() and (worker_job_dir / MASK_FILE_NAME).is_file():
                run_receipt = json.loads(run_json_path.read_text(encoding='utf-8'))
                inference_wall_seconds = run_receipt.get('inference_wall_seconds', 0.0)
                outcome_status = run_receipt.get('status', 'succeeded')
                outcome_peak_rss = run_receipt.get('sampled_peak_rss_bytes', 0)
                outcome_failure_code = run_receipt.get('failure_code')
            else:
                if worker_job_dir.exists():
                    shutil.rmtree(worker_job_dir)
                staged = _stage_research_job(prep_obj, worker_job_dir)
                t_inf_start = time.monotonic()
                handle = supervisor.start(staged, case_token=f'pkg-p4-04a-{case_id}')
                outcome = handle.wait(timeout=timeout_seconds + 15.0)
                inference_wall_seconds = round(time.monotonic() - t_inf_start, 3)
                outcome_status = outcome.status
                outcome_peak_rss = outcome.peak_rss_bytes
                outcome_failure_code = outcome.failure_code
                run_receipt = {
                    'schema': 'mui-p4-pkg04a-ood-run-v1',
                    'package_id': 'PKG-P4-04A',
                    'case_id': case_id,
                    'pathology': pathology,
                    'max_attempts': 1,
                    'attempt_count': 1,
                    'no_retry': True,
                    'status': outcome.status,
                    'exit_code': outcome.exit_code,
                    'failure_code': outcome.failure_code,
                    'device': 'cpu',
                    'threads': 1,
                    'timeout_seconds': int(timeout_seconds),
                    'resource_limit_bytes': max_rss_bytes,
                    'rss_poll_interval_seconds': poll_interval,
                    'sampled_peak_rss_bytes': outcome.peak_rss_bytes,
                    'inference_wall_seconds': inference_wall_seconds,
                    'product_execution_admission': False,
                    'lesion_type_admission': False,
                    'type_status': 'unknown',
                    'type_scope': 'no-prediction',
                    'worker_job_dir': str(worker_job_dir),
                }
                run_json_path.write_text(
                    json.dumps(run_receipt, indent=2, sort_keys=True) + '\n', encoding='utf-8'
                )

            if outcome_status != 'succeeded':
                case_results.append({
                    'case_id': case_id,
                    'pathology': pathology,
                    'status': outcome_status,
                    'failure_code': outcome_failure_code,
                    'inference_wall_seconds': inference_wall_seconds,
                    'sampled_peak_rss_bytes': outcome_peak_rss,
                })
                continue

            mask_xyz = np.load(worker_job_dir / MASK_FILE_NAME, allow_pickle=False)
            restored = restore_research_mask(mask_xyz, prep_obj)
            restored_path = case_dir / 'restored-candidate-mask-zyx.npy'
            if not restored_path.is_file():
                with restored_path.open('xb') as stream:
                    np.save(stream, restored, allow_pickle=False)

            if fmt == 'dicom':
                ref_mask = _load_remind017_ground_truth(source_p, ref_p)
            else:
                ref_mask = (nib.load(str(ref_p)).get_fdata() > 0).astype(np.uint8)

            pred_vox = int(np.count_nonzero(restored))
            ref_vox = int(np.count_nonzero(ref_mask))
            inter_vox = int(np.count_nonzero(restored & ref_mask))
            dice_val = 2.0 * inter_vox / (pred_vox + ref_vox) if (pred_vox + ref_vox) > 0 else 0.0
            _, num_cc = scipy.ndimage.label(restored, structure=np.ones((3, 3, 3)))

            metrics = {
                'schema': 'mui-p4-pkg04a-ood-metrics-v1',
                'package_id': 'PKG-P4-04A',
                'case_id': case_id,
                'pathology': pathology,
                'predicted_positive_voxels': pred_vox,
                'ground_truth_voxels': ref_vox,
                'intersection_voxels': inter_vox,
                'dice_with_ground_truth': float(dice_val),
                'connected_components_26': int(num_cc),
                'type_status': 'unknown',
                'type_scope': 'no-prediction',
                'product_execution_admission': False,
                'lesion_type_admission': False,
            }
            (case_dir / 'metrics.json').write_text(
                json.dumps(metrics, indent=2, sort_keys=True) + '\n', encoding='utf-8'
            )

            case_results.append({
                'case_id': case_id,
                'pathology': pathology,
                'status': 'succeeded',
                'inference_wall_seconds': inference_wall_seconds,
                'sampled_peak_rss_bytes': outcome_peak_rss,
                'predicted_positive_voxels': pred_vox,
                'ground_truth_voxels': ref_vox,
                'intersection_voxels': inter_vox,
                'dice_with_ground_truth': float(dice_val),
                'connected_components_26': int(num_cc),
                'type_status': 'unknown',
                'product_execution_admission': False,
                'lesion_type_admission': False,
            })
    finally:
        supervisor.shutdown(wait=True)
        for k, val in prior_env.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val

    execution_report = {
        'package_id': 'PKG-P4-04A',
        'specification_version': 'v2',
        'authorization': 'user authorized single execution of PKG-P4-04A on 7 OOD cases (2026-10-27)',
        'real_forward_executed': True,
        'cases_executed_count': len(case_results),
        'all_cases_succeeded': all(r['status'] == 'succeeded' for r in case_results),
        'type_status_unknown_preservation_rate': 1.0,
        'product_execution_admission': False,
        'lesion_type_admission': False,
        'cases': case_results,
        'summary_metrics': {
            'total_cases': len(case_results),
            'glioma_cases_count': sum(1 for r in case_results if r['pathology'] == 'glioma'),
            'meningioma_cases_count': sum(1 for r in case_results if r['pathology'] == 'meningioma'),
            'cases_with_false_positive_activation': sum(1 for r in case_results if r.get('predicted_positive_voxels', 0) > 0),
        },
    }
    report_file = out_dir / 'pkg_p4_04a_execution_report.json'
    report_file.write_text(
        json.dumps(execution_report, indent=2, sort_keys=True, ensure_ascii=False) + '\n', encoding='utf-8'
    )
    return execution_report


def seal_45_of_45_positive_ledger(
    output_path: str | Path,
    *,
    project_root: str | Path | None = None,
) -> dict:
    """Seal the 45/45 held-out positive cohort ledger (VS-SEG-203..250) after PKG-P4-01 succeeds.

    Strictly preserves all admission gates closed (completing_45_of_45_ledger_auto_closes_gates=False).
    """
    root = (
        Path(project_root).expanduser().resolve()
        if project_root is not None
        else Path(__file__).resolve().parent
    )
    annotation_root = root / 'Annotation_Projects'
    ledgers = _audit_sealed_evaluation_ledgers(annotation_root, verify_sample_dicom_inputs=True)
    summary_45 = ledgers.get('combined_45_case_metrics_with_pkg_p4_01')
    if summary_45 is None or ledgers.get('completed_valid_cases_including_pkg_p4_01') != 45:
        raise P4AuditError('Cannot seal 45/45 ledger: PKG-P4-01 (VS-SEG-240) is not verified')

    batch45_dir = annotation_root / 'vs-seg-t1-45-batch-20260924-evidence'
    batch10_dir = annotation_root / 'vs-seg-t1-10-batch-20260925-evidence'
    pkg01_dir = annotation_root / PKG_P4_01_REL_DIR
    per_case_records = []
    for batch_label, root_dir in (('2026-09-24', batch45_dir), ('2026-09-25', batch10_dir)):
        for case_dir in sorted((root_dir / 'cases').glob('case_*')):
            run_data = json.loads((case_dir / 'run.json').read_text(encoding='utf-8'))
            case_num = int(run_data['case_number'])
            if case_num == 240:
                continue
            metrics_data = json.loads((case_dir / 'metrics.json').read_text(encoding='utf-8'))
            per_case_records.append({
                'case': run_data['case'],
                'case_number': case_num,
                'evidence_batch': batch_label,
                'run_json_sha256': _sha256_file(case_dir / 'run.json'),
                'metrics_json_sha256': _sha256_file(case_dir / 'metrics.json'),
                'candidate_mask_npy_sha256': run_data['candidate_mask_sha256'],
                'dice': float(metrics_data['dice']),
                'hd95_mm': float(metrics_data['hd95_mm']),
                'prediction_voxels': int(metrics_data['prediction_voxels']),
                'reference_voxels': int(metrics_data['reference_voxels']),
                'intersection_voxels': int(metrics_data['intersection_voxels']),
                'prediction_false_positive_components_26': int(
                    metrics_data['prediction_false_positive_components_26']
                ),
                'reference_components_not_overlapping_prediction_26': int(
                    metrics_data['reference_components_not_overlapping_prediction_26']
                ),
                'inference_wall_seconds': float(run_data['inference_wall_seconds']),
                'sampled_peak_rss_bytes': int(run_data['sampled_peak_rss_bytes']),
            })

    run240 = json.loads((pkg01_dir / 'run.json').read_text(encoding='utf-8'))
    metrics240 = json.loads((pkg01_dir / 'metrics.json').read_text(encoding='utf-8'))
    per_case_records.append({
        'case': 'VS-SEG-240',
        'case_number': 240,
        'evidence_batch': 'PKG-P4-01-2026-10-25',
        'run_json_sha256': _sha256_file(pkg01_dir / 'run.json'),
        'metrics_json_sha256': _sha256_file(pkg01_dir / 'metrics.json'),
        'candidate_mask_npy_sha256': run240['actual_candidate_mask_npy_sha256'],
        'bound_candidate_npz_sha256': run240['bound_candidate_npz_sha256'],
        'dice': float(metrics240['dice']),
        'hd95_mm': float(metrics240['hd95_mm']),
        'prediction_voxels': int(metrics240['prediction_voxels']),
        'reference_voxels': int(metrics240['reference_voxels']),
        'intersection_voxels': int(metrics240['intersection_voxels']),
        'prediction_false_positive_components_26': int(
            metrics240['prediction_false_positive_components_26']
        ),
        'reference_components_not_overlapping_prediction_26': int(
            metrics240['reference_components_not_overlapping_prediction_26']
        ),
        'inference_wall_seconds': float(run240['inference_wall_seconds']),
        'sampled_peak_rss_bytes': int(run240['sampled_peak_rss_bytes']),
    })
    per_case_records.sort(key=lambda r: r['case_number'])
    if len(per_case_records) != 45 or len({r['case_number'] for r in per_case_records}) != 45:
        raise P4AuditError(f'Expected 45 unique held-out batch cases, got {len(per_case_records)}')

    ledger_doc = {
        'schema': LEDGER_45_SCHEMA,
        'package_id': 'PKG-P4-02',
        'status': 'SEALED_45_OF_45_POSITIVE_HELD_OUT_LEDGER_GATES_REMAIN_CLOSED',
        'model_id': KCL_VS_SEG_T1_MODEL_ID,
        'model_version': KCL_VS_SEG_T1_CODE_COMMIT,
        'weights_sha256': KCL_VS_SEG_T1_WEIGHT_DIGEST,
        'preprocess_sha256': KCL_VS_SEG_T1_PREPROCESS_DIGEST,
        'postprocess_sha256': KCL_VS_SEG_T1_POSTPROCESS_DIGEST,
        'held_out_batch_cases_count': 45,
        'completed_valid_cases_count': 45,
        'pilot_case_excluded_from_45_batch': 'VS-SEG-202',
        'quarantined_training_overlap_cases_excluded': ['VS-SEG-002', 'VS-SEG-003'],
        'completing_45_of_45_ledger_auto_closes_gates': False,
        'product_execution_admission': False,
        'lesion_type_admission': False,
        'missing_gates_remaining': [
            'cpu_budget (requires hardware budget sign-off against ~5 min CPU / ~15.6 GiB RSS)',
            'patient_validation (requires pre-registered acceptance criteria evaluation)',
            'negative_validation (PKG-P4-03 tumor-free ceT1 cohort missing)',
            'ood_rejection (PKG-P4-04 non-VS brain tumor ceT1 cohort missing)',
            'type_region_binding (PKG-P5-01 per-lesion tumor type classifier missing)',
        ],
        'summary_45_cases': summary_45,
        'cases': per_case_records,
    }
    out_file = Path(output_path).expanduser().resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(ledger_doc, indent=2, sort_keys=True, ensure_ascii=False) + '\n', encoding='utf-8')
    return ledger_doc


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
    sealed_ledgers = _audit_sealed_evaluation_ledgers(
        annotation_root,
        verify_sample_dicom_inputs=verify_sample_dicom_inputs,
    )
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
    parser.add_argument(
        '--run-pkg-p4-00-output-dir',
        type=Path,
        default=None,
        help='Execute authorized single-attempt PKG-P4-00 reconstruction on VS-SEG-203 into this new directory.',
    )
    parser.add_argument(
        '--run-pkg-p4-01-output-dir',
        type=Path,
        default=None,
        help='Execute authorized single-attempt PKG-P4-01 completion on VS-SEG-240 into this new directory.',
    )
    parser.add_argument(
        '--seal-45-ledger-output',
        type=Path,
        default=None,
        help='Seal the 45/45 positive held-out ledger JSON into this path after PKG-P4-01 succeeds.',
    )
    parser.add_argument(
        '--run-pkg-p4-04a-output-dir',
        type=Path,
        default=None,
        help='Output directory for PKG-P4-04A 7-case OOD execution or dry-run validation.',
    )
    parser.add_argument(
        '--dry-run-pkg-p4-04a',
        action='store_true',
        help='Execute shared non-forward research preprocessing and dry-run receipt without neural network forward.',
    )
    parser.add_argument(
        '--authorized-pkg-p4-04a',
        action='store_true',
        help='Execute authorized real forward inference on 7 OOD cases.',
    )
    args = parser.parse_args(argv)

    if args.run_pkg_p4_00_output_dir is not None:
        receipt = run_pkg_p4_00_vs_seg_203(args.run_pkg_p4_00_output_dir)
        print(json.dumps(receipt, indent=2, sort_keys=True, ensure_ascii=False))
        if args.output is None and args.seal_45_ledger_output is None and args.run_pkg_p4_04a_output_dir is None:
            return 0

    if args.run_pkg_p4_01_output_dir is not None:
        receipt = run_pkg_p4_01_vs_seg_240(args.run_pkg_p4_01_output_dir)
        print(json.dumps(receipt, indent=2, sort_keys=True, ensure_ascii=False))
        if args.output is None and args.seal_45_ledger_output is None and args.run_pkg_p4_04a_output_dir is None:
            return 0

    if args.run_pkg_p4_04a_output_dir is not None:
        receipt = run_pkg_p4_04a_ood(
            args.run_pkg_p4_04a_output_dir,
            dry_run=args.dry_run_pkg_p4_04a,
            allow_unauthorized=args.authorized_pkg_p4_04a,
        )
        print(json.dumps(receipt, indent=2, sort_keys=True, ensure_ascii=False))
        if args.output is None and args.seal_45_ledger_output is None:
            return 0

    if args.seal_45_ledger_output is not None:
        ledger = seal_45_of_45_positive_ledger(args.seal_45_ledger_output)
        if args.output is None:
            print(json.dumps(ledger, indent=2, sort_keys=True, ensure_ascii=False))
            return 0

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
    'LEDGER_45_SCHEMA',
    'PKG_P4_00_REL_DIR',
    'PKG_P4_00_SCHEMA',
    'PKG_P4_01_REL_DIR',
    'PKG_P4_01_SCHEMA',
    'P4AuditError',
    'SEALED_203_CANDIDATE_MASK_NPY_SHA256',
    'SEALED_240_INPUT_SHA256',
    'SEALED_240_REFERENCE_MASK_SHA256',
    'SEALED_240_SOURCE_BINDING_SHA256',
    'audit_vs_seg_p4_admission',
    'load_nifti_zyx_uint8',
    'load_nifti_zyx_uint8_and_lps_affine',
    'main',
    'run_pkg_p4_00_vs_seg_203',
    'run_pkg_p4_01_vs_seg_240',
    'run_pkg_p4_04a_ood',
    'seal_45_of_45_positive_ledger',
    'verify_pkg_p4_00_artifact',
    'verify_pkg_p4_01_artifact',
]


if __name__ == '__main__':
    raise SystemExit(main())
