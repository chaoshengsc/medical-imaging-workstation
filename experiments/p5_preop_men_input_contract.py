"""Preoperative MEN native-space contract. No downloader, encoder or fit.

The CLI prepares a NOT_READY plan from existing source evidence only. Paired
snapshots supplied to the pure validator are never proof of clinical source
attestation, training permission, original DICOM space, or model performance.
"""
from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path

import numpy as np

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path: sys.path.insert(0, str(_ROOT))
from experiments import p5_men_archive_directory_probe as source
from experiments import p5_native_feature_input_preflight as native

SCHEMA = 'MUI_PREOP_MEN_INPUT_CONTRACT_V1'
FRAME = 'SRI24_ATLAS_RAS_MM'
MAX_COMPRESSED = 128*1024**2
MAX_PLAIN = 512*1024**2
ORIGINS = ('PROTOCOL_FIXTURE', 'UNATTESTED_LOCAL_SNAPSHOTS')


class PreopMenRejected(ValueError): pass


def need(ok, reason):
    if not ok: raise PreopMenRejected(reason)


def sha(raw): return hashlib.sha256(raw).hexdigest()


def json_sha(value):
    """Canonical derived-registry digest, never a raw author-document SHA."""
    return sha(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode())


def _member(name):
    need(isinstance(name, str) and 0 < len(name) <= 1024 and '\\' not in name
         and not Path(name).is_absolute() and all(p not in ('', '.', '..') for p in name.split('/'))
         and name.endswith('.nii.gz'), 'unsafe_or_unsupported_member')


def validate_binding(record, *, expected_record_sha256, group_proof, expected_group_sha256):
    record, group_proof = copy.deepcopy(record), copy.deepcopy(group_proof)
    need(isinstance(record, dict) and json_sha(record) == expected_record_sha256, 'case_evidence_sha')
    need(set(record) == {'schema', 'origin', 'source', 'source_index_sha256', 'case_id', 'exam_id',
        'patient_group_id', 'grouping_evidence_sha256', 'coordinate_frame', 'image', 'reference'}, 'case_evidence_fields')
    need(record['schema'] == SCHEMA and record['origin'] in ORIGINS, 'case_evidence_origin')
    need(json_sha(record['source']) == json_sha(source.TARGET) and record['source_index_sha256'] == source.SOURCE_INDEX,
         'wrong_preoperative_source')
    need(record['coordinate_frame'] == FRAME, 'atlas_is_not_original_DICOM_space')
    need(all(isinstance(record[k], str) and 0 < len(record[k]) <= 160 for k in
             ('case_id', 'exam_id', 'patient_group_id')), 'case_exam_patient_identity')
    need(isinstance(group_proof, dict) and json_sha(group_proof) == expected_group_sha256
         and record['grouping_evidence_sha256'] == expected_group_sha256
         and group_proof.get('origin') == record['origin']
         and json_sha(group_proof.get('source')) == json_sha(source.TARGET),
         'patient_group_unproven')
    links = group_proof.get('links')
    need(isinstance(links, list) and all(isinstance(r, dict) for r in links), 'grouping_links')
    selected = [r for r in links if r.get('case_id') == record['case_id']]
    need(len(selected) == 1, 'case_group_missing_or_ambiguous')
    link = selected[0]
    need(all(link.get(k) == record[k] for k in ('case_id', 'exam_id', 'patient_group_id')),
         'patient_group_or_exam_changed')
    for key, role in (('image', 't1c'), ('reference', 'seg')):
        ref = record[key]
        need(isinstance(ref, dict) and set(ref) == {'role', 'member', 'bytes', 'sha256'}
             and ref['role'] == role and type(ref['bytes']) is int and 0 < ref['bytes'] <= MAX_COMPRESSED
             and isinstance(ref['sha256'], str) and len(ref['sha256']) == 64
             and set(ref['sha256']) <= set('0123456789abcdef'), 'member_role_or_bound')
        _member(ref['member'])
        need(link.get(role+'_member') == ref['member'], 'case_member_role_changed')
    need(record['image']['member'] != record['reference']['member'], 'image_reference_same_member')
    return record


def _plain(raw, ref):
    need(isinstance(raw, bytes) and len(raw) == ref['bytes'] <= MAX_COMPRESSED and sha(raw) == ref['sha256'],
         'member_snapshot_sha_or_size')
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream: plain = stream.read(MAX_PLAIN+1)
    except (OSError, EOFError) as exc: raise PreopMenRejected('gzip_snapshot_invalid') from exc
    need(348 <= len(plain) <= MAX_PLAIN, 'nifti_plain_bound')
    return plain


def core_labels(values):
    # Author ontology is 0/1(NET)/2(SNFH)/3(ET). Unknown 4 is rejected,
    # rather than interpreted using a different BraTS task's label convention.
    need(isinstance(values, np.ndarray) and values.ndim == 3 and np.isfinite(values).all(), 'label_array')
    need(np.isin(values, [0, 1, 2, 3]).all(), 'unsupported_author_label')
    result = np.isin(values, [1, 3]).astype(np.uint8)
    need(bool(result.any()), 'tumor_core_empty')
    return result


def validate_snapshots(record, *, expected_record_sha256, group_proof, expected_group_sha256,
                       image_bytes, reference_bytes):
    record = validate_binding(record, expected_record_sha256=expected_record_sha256,
        group_proof=group_proof, expected_group_sha256=expected_group_sha256)
    image_plain = _plain(image_bytes, record['image']); reference_plain = _plain(reference_bytes, record['reference'])
    import nibabel as nib
    import SimpleITK as sitk
    try:
        seg_header = nib.Nifti1Header.from_fileobj(io.BytesIO(reference_plain))
        slope, intercept = seg_header.get_slope_inter()
        need(slope in (None, 1.) and intercept in (None, 0.), 'label_scaling_not_identity')
        image, image_lps, image_info = native.read_native({'plain': image_plain}, 'image')
        labels, labels_lps, label_info = native.read_native({'plain': reference_plain}, 'image')
    except native.NativeInputRejected as exc: raise PreopMenRejected(str(exc)) from exc
    except (ValueError, OSError, EOFError) as exc:
        if isinstance(exc, PreopMenRejected): raise
        raise PreopMenRejected('native_snapshot_invalid') from exc
    need(image.shape == labels.shape, 'image_label_shape')
    points = native.outside_corners(image.shape[::-1])
    grid_error = native.max_affine_error(image_lps, labels_lps, points)
    need(grid_error <= .001, 'image_label_full_world_grid')
    core = core_labels(labels)
    with tempfile.TemporaryDirectory(prefix='preop-men-contract-') as tmp:
        for name, raw, array, affine in (('image', image_bytes, image, image_lps),
                                        ('labels', reference_bytes, labels, labels_lps)):
            path = Path(tmp)/(name+'.nii.gz'); path.write_bytes(raw)
            try: runtime = sitk.ReadImage(str(path))
            except RuntimeError as exc: raise PreopMenRejected('independent_runtime_read_failed') from exc
            need(np.array_equal(sitk.GetArrayFromImage(runtime).astype(np.float32), array),
                 'independent_axis_or_values_changed')
            try: native.compare_runtime_geometry(affine, runtime, points)
            except native.NativeInputRejected as exc: raise PreopMenRejected(str(exc)) from exc
    components = sitk.ConnectedComponent(sitk.GetImageFromArray(core), True)
    component_count = int(sitk.GetArrayFromImage(components).max())
    counts = {str(i): int(np.count_nonzero(labels == i)) for i in range(4)}
    for info in (image_info, label_info):
        info['axis_conversion'] = 'NIFTI_XYZ_RAS_TO_ZYX_ATLAS_LPS'
        info['coordinate_frame'] = 'SRI24_ATLAS_LPS_MM'
    result = {'schema': SCHEMA, 'origin': record['origin'], 'status': 'PAIRED_SNAPSHOT_TECHNICAL_CONSISTENCY_ONLY',
        'case_id': record['case_id'], 'exam_id': record['exam_id'], 'patient_group_id': record['patient_group_id'],
        'case_evidence_sha256': expected_record_sha256, 'grouping_evidence_sha256': expected_group_sha256,
        'registry_digest_kind': 'CANONICAL_JSON_NOT_RAW_AUTHOR_DOCUMENT',
        'source': copy.deepcopy(source.TARGET), 'coordinate_frame': 'SRI24_ATLAS_LPS_MM', 'original_DICOM_identity': None,
        'image_member_sha256': record['image']['sha256'], 'reference_member_sha256': record['reference']['sha256'],
        'image': image_info, 'reference': label_info, 'shape_zyx': list(core.shape),
        'axis_conversion': 'NIFTI_XYZ_RAS_TO_ZYX_ATLAS_LPS_NOT_ORIGINAL_PATIENT_SPACE',
        'image_label_corner_error_mm': grid_error, 'affine_lps_sha256': sha(image_lps.tobytes()),
        'label_counts': counts, 'core_labels': [1, 3], 'core_voxels': int(core.sum()),
        'core_sha256': sha(core.tobytes()), 'components_26': component_count, 'largest_component_selected': False,
        'components_are_not_verified_distinct_lesions': True,
        'lesion_type_status': 'unknown', 'patient_group_binding_consistent': True,
        'actual_source_attested': False, 'pathology_confirmed_for_region': False,
        'usable_for_training': False, 'real_fit_allowed': False, 'product_admitted': False,
        'can_overlay_original_DICOM': False, 'new_encoder_forwards': 0, 'fit_runs': 0}
    return core, result


def _report_contract(result):
    need(isinstance(result, dict) and result.get('schema') == SCHEMA and result.get('origin') in ORIGINS
         and result.get('status') == 'PAIRED_SNAPSHOT_TECHNICAL_CONSISTENCY_ONLY'
         and result.get('coordinate_frame') == 'SRI24_ATLAS_LPS_MM'
         and result.get('lesion_type_status') == 'unknown'
         and result.get('core_labels') == [1, 3] and result.get('largest_component_selected') is False
         and result.get('components_are_not_verified_distinct_lesions') is True
         and json_sha(result.get('source')) == json_sha(source.TARGET)
         and all(result.get(k) is False for k in ('actual_source_attested', 'pathology_confirmed_for_region',
             'usable_for_training', 'real_fit_allowed', 'product_admitted', 'can_overlay_original_DICOM')),
         'report_qualification_changed')
    need(result.get('original_DICOM_identity') is None and result.get('new_encoder_forwards') == 0
         and result.get('fit_runs') == 0, 'report_execution_or_DICOM_claim')
    counts = result.get('label_counts'); shape = result.get('shape_zyx')
    need(isinstance(counts, dict) and set(counts) == {'0', '1', '2', '3'}
         and all(type(v) is int and v >= 0 for v in counts.values())
         and isinstance(shape, list) and len(shape) == 3 and all(type(n) is int and n > 0 for n in shape),
         'report_counts_or_shape')
    cells = 1
    for n in shape: cells *= n
    need(sum(counts.values()) == cells and type(result.get('core_voxels')) is int
         and result['core_voxels'] == counts['1']+counts['3'] > 0
         and type(result.get('components_26')) is int and 0 < result['components_26'] <= result['core_voxels'],
         'report_core_semantics_changed')


def save_report(path, result):
    result = copy.deepcopy(result)
    _report_contract(result)
    path = Path(path); need(not path.exists() and not path.is_symlink(), 'report_already_exists')
    raw = json.dumps(result, sort_keys=True, allow_nan=False).encode(); pin = sha(raw)
    need(len(raw) <= 65536, 'report_size')
    fd, name = tempfile.mkstemp(prefix='.'+path.name, suffix='.pending', dir=path.parent)
    pending = Path(name); published = False
    try:
        with os.fdopen(fd, 'wb') as stream: stream.write(raw)
        load_report(pending, expected_sha256=pin, expected_binding=result)
        os.link(pending, path); published = True
        load_report(path, expected_sha256=pin, expected_binding=result)
    except BaseException:
        if published and path.exists() and path.samefile(pending): path.unlink()
        raise
    finally: pending.unlink(missing_ok=True)
    return pin


def load_report(path, *, expected_sha256, expected_binding):
    with Path(path).open('rb') as stream: raw = stream.read(65537)
    need(len(raw) <= 65536 and sha(raw) == expected_sha256, 'saved_report_sha_or_limit')
    try: value = json.loads(raw)
    except ValueError as exc: raise PreopMenRejected('saved_report_invalid_json') from exc
    _report_contract(value)
    need(value == expected_binding, 'saved_report_binding_changed')
    return value


def prepare_plan():
    evidence = source.source_contract()  # Existing local source index only.
    return {'schema': SCHEMA, 'status': 'NOT_READY', 'executable': False, 'source': copy.deepcopy(source.TARGET),
        'source_evidence': evidence, 'coordinate_frame': FRAME,
        'core_labels': [1, 3], 'excluded_known_label': 2, 'unknown_label_4': 'REJECT_NOT_TUMOR_OR_SILENT_BACKGROUND',
        'actual_cases': None, 'member_sha256': None, 'patient_group_evidence': None,
        'actual_transfer_bytes': None, 'actual_unpacked_bytes': None,
        'proposed_max_patients': 2, 'proposed_max_members': 4,
        'supported_native_subset': {'format': 'NIFTI1_GZIP', 'units': 'mm', 'scalar_dimensions': 3,
            'qform_and_sform': 'BOTH_ACTIVE_CONSISTENT', 'corner_tolerance_mm': .001,
            'shear': 'UNSUPPORTED', 'unsupported_is_not_dataset_invalidity': True},
        'per_member_compressed_limit': MAX_COMPRESSED, 'per_member_plain_limit': MAX_PLAIN,
        'missing': ['real_directory_and_exact_T1c_seg_members', 'reviewed_source_snapshot_and_member_hashes',
            'explicit_patient_exam_grouping_evidence', 'exact_transfer_and_disk_budget',
            'specific_new_member_acquisition_and_input_read_authorization'],
        'pending_directory_request_sha256': '6f9abecbf739cfa35ee29b113aeacdcb607c21ef8895b66ec3c25f600e75050a',
        'no_new_question_or_directory_execution': True, 'no_full_archive_fallback': True,
        'atlas_to_original_DICOM_inverse_transform_available': False,
        'network_requests': 0, 'credential_reads': 0, 'actual_new_MR_reads': 0,
        'new_encoder_forwards': 0, 'fit_runs': 0, 'execution_argv': None, 'type_status': 'unknown'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(); value = prepare_plan()
    with args.output.open('x') as stream: json.dump(value, stream, sort_keys=True, indent=2)
    print(json.dumps({'status': value['status'], 'executable': False, 'network_requests': 0}))
    return 0


if __name__ == '__main__': raise SystemExit(main())
