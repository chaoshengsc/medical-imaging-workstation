"""One-case native NIfTI/reference-region preparation; no model or type admission.

RESEARCH_NIFTI_IMAGE_MASK_BINDING_V1 keeps original files and reference semantics.
Only the fixed, externally pinned MEN0002 input is exposed through the public CLI.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import itertools
import json
import os
import shutil
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CASE = 'BraTS-MEN-RT-0002-1'
CONTRACT = 'RESEARCH_NIFTI_IMAGE_MASK_BINDING_V1'
INPUT_SHA = '142a661f54b66d78de476b6be71828e440100a7f9b664dfa8e7f3a2555227d79'
INDEX_SHA = '65802f16f2326c8ec6108292e8b1d23dab9d0a04e764f64999dace6eb06e71c8'
MAX_ARCHIVE = 16*1024**3
MAX_MEMBER = 256*1024**2
MAX_PLAIN = 512*1024**2


class NativeInputRejected(ValueError):
    pass


def require(ok, code):
    if not ok:
        raise NativeInputRejected(code)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1024**2), b''):
            h.update(block)
    return h.hexdigest()


def pinned_json(path, expected):
    with Path(path).open('rb') as f:
        snapshot = f.read(16*1024**2+1)
    require(len(snapshot) <= 16*1024**2 and sha(snapshot) == expected, 'input_manifest_sha')
    return json.loads(snapshot)


def fixed_input(path, expected_sha):
    require(expected_sha == INPUT_SHA, 'unapproved_inputs_pin')
    inputs = pinned_json(path, expected_sha)
    index = pinned_json(Path(path).parent/'evidence-index.json', INDEX_SHA)
    rows = [r for r in inputs['records'] if r['patient_id'] == CASE]
    require(len(rows) == 1, 'fixed_case_missing_or_duplicate')
    record = rows[0]
    require(record['source_dataset'] == 'BraTS2024_MEN_RT' and record['current_feature_generation_eligible'] is False,
            'source_or_medical_scope_changed')
    archives = {r['archive'] for r in record['raw_inputs']}
    require(len(archives) == 1, 'paired_archive_count')
    item = next(a for a in index['archives'] if a['path'] in archives)
    path = (ROOT/item['path']).resolve()
    require(path.is_relative_to(ROOT/'Annotation_Projects'), 'archive_outside_assets')
    return record, dict(item, path=path)


def capture_members(record, archive, work):
    """Hash one archive FD; each decoded member is its own externally pinned snapshot.

    Only selected member bytes are captured, bounded and independently hashed,
    then written to private fixed filenames. ZIP path names are never extracted.
    Swapping the source path cannot change the captured member bytes being decoded.
    """
    patient = record['patient_id']
    require(patient.startswith('BraTS-MEN-RT-'), 'unsupported_case_identity')
    entries = record['raw_inputs']
    require(len(entries) == 2 and {e['role'] for e in entries} == {'image', 'reference'}, 'image_mask_role_count')
    prefix = f'BraTS-MEN-RT-Train-v2/{patient}/{patient}'
    for e in entries:
        suffix = 't1c' if e['role'] == 'image' else 'gtv'
        require(e['member'] == f'{prefix}_{suffix}.nii.gz' and e['archive'] == str(archive['relative_path']), 'case_or_member_role')
    captured = {}
    with Path(archive['path']).open('rb') as stream:
        h = hashlib.sha256(); count = 0
        for b in iter(lambda: stream.read(1024**2), b''):
            count += len(b); require(count <= MAX_ARCHIVE, 'archive_size')
            h.update(b)
        require(count == archive['bytes'] and h.hexdigest() == archive['sha256'], 'archive_sha_or_size')
        stream.seek(0)
        with zipfile.ZipFile(stream) as z:
            infos = z.infolist(); names = [i.filename for i in infos]
            require(len(names) == len(set(names)), 'duplicate_zip_member')
            for e in entries:
                require(names.count(e['member']) == 1, 'selected_member_missing')
                info = z.getinfo(e['member'])
                require(not info.flag_bits & 1 and 0 < info.file_size <= MAX_MEMBER
                        and info.file_size == e['member_bytes'], 'member_expansion_limit')
                with z.open(info) as src:
                    snapshot = src.read(MAX_MEMBER+1)
                require(len(snapshot) == info.file_size and sha(snapshot) == e['member_sha256'], 'member_sha_or_size')
                with gzip.GzipFile(fileobj=io.BytesIO(snapshot)) as src:
                    plain = src.read(MAX_PLAIN+1)
                require(0 < len(plain) <= MAX_PLAIN, 'nifti_expansion_limit')
                private = work/(e['role']+'.nii.gz')
                with private.open('xb') as dest:
                    dest.write(snapshot)
                private.chmod(0o600)
                captured[e['role']] = {'plain': plain, 'private': private, 'compressed_sha256': sha(snapshot),
                    'plain_sha256': sha(plain), 'member': e['member']}
    return captured


def outside_corners(shape_xyz):
    return list(itertools.product(*((-.5, float(n)-.5) for n in shape_xyz)))


def max_affine_error(left, right, points):
    import numpy as np
    xyz1 = np.c_[points, np.ones(len(points))]
    return float(np.linalg.norm((xyz1 @ left.T-xyz1 @ right.T)[:, :3], axis=1).max())


def read_native(snapshot, role):
    import nibabel as nib
    import numpy as np
    image = nib.Nifti1Image.from_bytes(snapshot['plain'])  # includes extensions and vox_offset
    header = image.header
    shape = image.shape
    require(len(shape) == 3 and all(n > 0 for n in shape) and np.prod(shape) <= 128*1024**2,
            'scalar_3d_shape')
    require(header.get_data_dtype().kind in 'iuf', 'non_scalar_numeric_dtype')
    require(header.get_xyzt_units()[0] == 'mm', 'native_units_not_mm')
    require(np.isfinite(header.get_zooms()).all() and all(v > 0 for v in header.get_zooms()), 'native_spacing')
    q, qc = header.get_qform(coded=True); s, sc = header.get_sform(coded=True)
    require(qc > 0 and sc > 0 and q is not None and s is not None, 'both_native_forms_required')
    for affine in (q, s):
        require(np.isfinite(affine).all() and abs(np.linalg.det(affine[:3, :3])) > 1e-12, 'invalid_native_affine')
        lengths = np.linalg.norm(affine[:3, :3], axis=0); directions = affine[:3, :3]/lengths
        require(np.allclose(directions.T@directions, np.eye(3), rtol=0, atol=1e-6), 'native_shear_unsupported')
    error = max_affine_error(q, s, outside_corners(shape))
    require(error <= .001, 'qform_sform_corner_mismatch')
    values = image.get_fdata(dtype=np.float32)
    require(np.isfinite(values).all(), 'nonfinite_native_values')
    if role == 'reference':
        require(np.all((values == 0) | (values == 1)) and np.count_nonzero(values) > 0, 'reference_not_nonempty_binary')
        values = values.astype(np.uint8)
    ras_to_lps = np.diag([-1., -1., 1., 1.])
    return np.ascontiguousarray(values.transpose(2, 1, 0)), ras_to_lps@s, {
        'shape_xyz': list(shape), 'units': 'mm', 'qform_code': int(qc), 'sform_code': int(sc),
        'qform_sform_corner_error_mm': error, 'extensions_count': len(header.extensions),
        'axis_conversion': 'NIFTI_XYZ_RAS_TO_ARRAY_ZYX_AND_PATIENT_LPS', 'full_payload_and_extensions_read': True}


def compare_runtime_geometry(affine, image, points):
    import numpy as np
    require(np.isfinite(affine).all(), 'native_oracle_bad_affine')
    require(image.GetDimension() == 3 and np.isfinite(image.GetOrigin()).all()
            and np.isfinite(image.GetSpacing()).all() and min(image.GetSpacing()) > 0
            and np.isfinite(image.GetDirection()).all(), 'runtime_geometry_nonfinite_or_nonpositive')
    maximum = 0.
    for p in points:
        predicted = (affine @ np.r_[p, 1])[:3]
        actual = np.asarray(image.TransformContinuousIndexToPhysicalPoint(tuple(float(v) for v in p)))
        delta = predicted-actual; error = float(np.linalg.norm(delta))
        require(np.isfinite(predicted).all() and np.isfinite(actual).all()
                and np.isfinite(delta).all() and np.isfinite(error), 'runtime_geometry_nonfinite_point')
        maximum = max(maximum, error)
    require(maximum <= .001, 'independent_native_geometry_mismatch')
    return maximum


def validate_pair(captured):
    import numpy as np
    import SimpleITK as sitk
    from neurovfm_lesion_feature_probe import array_digest
    image, a, image_info = read_native(captured['image'], 'image')
    mask, b, mask_info = read_native(captured['reference'], 'reference')
    require(image.shape == mask.shape, 'image_mask_shape')
    corners = outside_corners(image.shape[::-1])
    pair_error = max_affine_error(a, b, corners)
    require(pair_error <= .001, 'image_mask_world_grid')
    actual_image = sitk.ReadImage(str(captured['image']['private']))
    actual_mask = sitk.ReadImage(str(captured['reference']['private']))
    require(actual_image.GetDimension() == actual_mask.GetDimension() == 3
            and actual_image.GetNumberOfComponentsPerPixel() == actual_mask.GetNumberOfComponentsPerPixel() == 1,
            'runtime_scalar_image')
    require(np.array_equal(sitk.GetArrayFromImage(actual_image).astype(np.float32), image)
            and np.array_equal(sitk.GetArrayFromImage(actual_mask), mask), 'independent_native_array_axis_or_value_mismatch')
    image_error = compare_runtime_geometry(a, actual_image, corners)
    mask_error = compare_runtime_geometry(b, actual_mask, corners)
    xyz = np.argwhere(mask)[:, ::-1]
    offsets = list(itertools.product((-.5, .5), repeat=3))
    maximum = 0.
    for centre in xyz:
        points = [centre, *(centre+off for off in offsets)]
        maximum = max(maximum, compare_runtime_geometry(a, actual_image, points), compare_runtime_geometry(b, actual_mask, points))
    return image, mask, a, {'image': image_info, 'reference': mask_info, 'image_mask_corner_error_mm': pair_error,
        'native_image_outer_corner_error_mm': image_error, 'native_mask_outer_corner_error_mm': mask_error,
        'foreground_centres_and_corners_per_image': len(xyz)*9, 'foreground_oracle_max_error_mm': maximum,
        'source_array_sha256': array_digest(image), 'reference_array_sha256': array_digest(mask),
        'source_affine_lps_sha256': array_digest(a), 'source_foreground_voxels': len(xyz)}


def official_prepare(private_path):
    from unittest.mock import patch

    from neurovfm_lesion_feature_probe import SOURCE, physical_affine
    from neurovfm_real_input_technical_probe import _load_official_preprocessor
    from neurovfm_static_audit import _verify_source_manifest
    source_contract = _verify_source_manifest(SOURCE)
    cls, _ = _load_official_preprocessor(SOURCE)
    io_module = sys.modules['neurovfm.data.io']; pp_module = sys.modules['neurovfm.pipelines.preprocessor']
    raw_load, raw_process, raw_array = io_module.load_nifti_file, io_module.preprocess_image, pp_module.prepare_for_inference
    trace = {}
    def loaded(*args, **kwargs):
        image = raw_load(*args, **kwargs); require(image is not None, 'official_native_load_failed')
        trace['loaded'] = image
        return image
    def processed(*args, **kwargs):
        image = raw_process(*args, **kwargs); trace['processed'] = image
        trace['affine'] = physical_affine(image)
        return image
    def array(*args, **kwargs):
        result = raw_array(*args, **kwargs); require(result is not None, 'official_array_failed')
        trace.update(values=result[0][0], foreground=result[1], view=result[2])
        return result
    with patch.object(io_module, 'load_nifti_file', side_effect=loaded), \
         patch.object(io_module, 'preprocess_image', side_effect=processed), \
         patch.object(pp_module, 'prepare_for_inference', side_effect=array):
        batch = cls().load_study([private_path], modality='mri')
    trace['official_source'] = source_contract
    trace['tokenizer'] = sys.modules['neurovfm.data.preprocess'].tokenize_volume
    return batch, trace


def prepare_pair(record, archive, work, *, prepare=None):
    import numpy as np
    from neurovfm_lesion_feature_probe import (
        PATCH,
        array_digest,
        nearest_neighbor_footprints,
        recover_token_selection,
        validate_groups,
        validate_support_sets,
        verify_loaded_lattice,
        voxel_support_coverage,
    )
    captured = capture_members(record, archive, work)
    image, mask, affine, spatial = validate_pair(captured)
    batch, trace = (prepare or official_prepare)(captured['image']['private'])
    require(all(file_sha(v['private']) == v['compressed_sha256'] for v in captured.values()), 'private_snapshot_changed')
    from neurovfm_lesion_feature_probe import physical_affine
    loaded_error = verify_loaded_lattice(affine, physical_affine(trace['loaded']), image.shape)
    full, coords, _ = trace['tokenizer'](trace['values'], trace['foreground'], patch_size=PATCH, remove_background=False)
    full = full.astype(np.float32)
    nn, nn_info = nearest_neighbor_footprints(mask, affine, trace['affine'], trace['processed'].GetSize(), trace['view'], allow_empty=True)
    support, coverage = voxel_support_coverage(mask, affine, trace['affine'], trace['loaded'], trace['processed'], trace['view'], coords, nn)
    default = batch['coords'].numpy()
    selected, recovery = recover_token_selection(full, coords, batch['img'].numpy(), default, np.array(sorted(support), dtype=int))
    chosen = coords[selected]; chosen_set = {tuple(c) for c in chosen}
    validate_support_sets(set(), nn, support, support, chosen_set)
    lesion = [i for i, c in enumerate(chosen) if tuple(c) in support]
    defaults = {tuple(c) for c in default}
    controls = sorted((i for i, c in enumerate(chosen) if tuple(c) not in support and tuple(c) in defaults), key=lambda i: tuple(chosen[i]))[:len(lesion)]
    validate_groups(lesion, controls)
    require(np.isfinite(full[selected]).all() and len(selected) <= 512, 'prepared_values_or_budget')
    return {'spatial': spatial, 'official_source': trace.get('official_source', {'scope': 'PROTOCOL_FIXTURE_NOT_UPSTREAM_RUN'}),
        'official_loaded_corner_error_mm': loaded_error, 'support_coverage': coverage,
        'nearest_neighbor': nn_info, 'recovery': recovery, 'lesion_token_indices': lesion, 'control_token_indices': controls,
        'token_coordinates_sha256': array_digest(chosen), 'selected_patch_values_sha256': array_digest(full[selected]),
        'source_member_sha256': {k: v['compressed_sha256'] for k, v in captured.items()},
        'reference_identity': 'REFERENCE_RADIOTHERAPY_GTV_NOT_ADJUDICATED_LESION'}


def child(work, inputs_path, inputs_sha):
    result = {'case': CASE, 'contract': CONTRACT, 'status': 'STOPPED_BEFORE_FORWARD',
        'spatial_input_preparation': 'NOT_RUN', 'medical_qualification': 'NOT_READY', 'usable_for_training': False,
        'pathology_confirmed_for_region': False, 'real_fit_allowed': False, 'type_status': 'unknown',
        'encoder_constructed': False, 'head_constructed': False, 'weight_loads': 0,
        'forward_intents': 0, 'encoder_forwards': 0, 'fit_runs': 0}
    try:
        deadline = time.monotonic()+900
        while not (work/'permit').exists():
            require(time.monotonic() < deadline, 'monitor_permit_missing'); time.sleep(.02)
        import torch
        torch.set_num_threads(4); torch.set_num_interop_threads(1)
        record, archive = fixed_input(inputs_path, inputs_sha)
        archive['relative_path'] = record['raw_inputs'][0]['archive']
        result['input_identity'] = 'PASS'
        result['prepared'] = prepare_pair(record, archive, work)
        result.update(status='NATIVE_NIFTI_TECHNICAL_PREPARATION_PASSED', spatial_input_preparation='PASS')
    except Exception as exc:
        result['error_type'] = type(exc).__name__
        result['failure_code'] = str(exc) if isinstance(exc, NativeInputRejected) else (
            str(exc) if type(exc).__name__ == 'ProbeRejected' else 'native_preparation_exception')
    with (work/'result.json').open('x') as f: json.dump(result, f, indent=2, allow_nan=False)


def parent(output, inputs, inputs_sha):
    require(not output.parent.exists(), 'output_directory_exists')
    output.parent.mkdir()
    from remind_mr_input_preflight import supervise
    work = Path(tempfile.mkdtemp(prefix='native-', dir=output.parent))
    command = [sys.executable, str(Path(__file__).resolve()), '--inputs', str(inputs.resolve()), '--inputs-sha256', inputs_sha,
               '--case', CASE, '--preflight-only', '--child-work', str(work)]
    resource = supervise(command, work, timeout=900, rss_limit=12*1024**3)
    result = {'case': CASE, 'status': resource['status'], 'resources': resource, 'planned_cases': 1,
        'attempted_cases': int(resource.get('child_launched', False)), 'encoder_forwards': 0, 'fit_runs': 0,
        'medical_qualification': 'NOT_READY', 'spatial_input_preparation': 'NOT_RUN',
        'usable_for_training': False, 'real_fit_allowed': False, 'pathology_confirmed_for_region': False,
        'forward_intent_exists': (work/'forward-intent.json').exists()}
    if resource['status'] == 'COMPLETED' and (work/'result.json').is_file(): result.update(json.loads((work/'result.json').read_text()))
    result['succeeded_cases'] = int(result['status'] == 'NATIVE_NIFTI_TECHNICAL_PREPARATION_PASSED')
    result['failed_cases'] = result['attempted_cases']-result['succeeded_cases']; result['not_run_cases'] = 1-result['attempted_cases']
    if (work/'child.log').is_file(): shutil.copyfile(work/'child.log', output.parent/'child.log')
    if resource['cleanup_confirmed']:
        try:
            shutil.rmtree(work); result['temporary_files_removed'] = True
        except OSError:
            result.update(status='STOP_CLEANUP', temporary_files_removed=False)
            result['succeeded_cases'] = 0; result['failed_cases'] = result['attempted_cases']
    result['implementation_sha256'] = {n: file_sha(ROOT/n) for n in ('experiments/p5_native_feature_input_preflight.py',
        'tests/test_p5_native_feature_input_preflight.py', 'experiments/neurovfm_lesion_feature_probe.py',
        'experiments/neurovfm_real_input_technical_probe.py', 'experiments/neurovfm_static_audit.py',
        'experiments/neurovfm_static_source_manifest.json', 'experiments/remind_mr_input_preflight.py')}
    result['inputs_sha256'] = inputs_sha
    with output.open('x') as f: json.dump(result, f, indent=2, allow_nan=False)
    print(json.dumps({k: result.get(k) for k in ('status', 'spatial_input_preparation', 'medical_qualification', 'encoder_forwards')}))
    return 0 if result['succeeded_cases'] else 1


def main():
    for key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS',
                'NUMEXPR_NUM_THREADS', 'ITK_GLOBAL_DEFAULT_NUMBER_OF_THREADS'): os.environ[key] = '4'
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--inputs', type=Path, required=True); p.add_argument('--inputs-sha256', required=True)
    p.add_argument('--case', required=True); p.add_argument('--preflight-only', action='store_true', required=True)
    p.add_argument('--output', type=Path); p.add_argument('--child-work', type=Path, help=argparse.SUPPRESS)
    args = p.parse_args(); require(args.case == CASE and args.inputs_sha256 == INPUT_SHA, 'case_or_pin_not_authorized')
    if args.child_work: return child(args.child_work, args.inputs, args.inputs_sha256)
    require(args.output is not None, 'output_required')
    return parent(args.output, args.inputs, args.inputs_sha256)


if __name__ == '__main__': raise SystemExit(main())
