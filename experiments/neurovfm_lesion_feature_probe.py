"""Single-case CPU token feature probe; unknown type, no clinical inference."""
import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CASE = 'VS-SEG-203'
CANDIDATE = ROOT/'Annotation_Projects/goal-20261024/P4-vs-seg-pkg00-203/VS-SEG-203_bound_candidate.npz'
CANDIDATE_SHA = '9a367ec6afbbd8ca156e1500e05d659319e98caf366f37299e9b8ca572eae11d'
SOURCE = ROOT/'Annotation_Projects/neurovfm-static-20260923/source'
DICOM = ROOT/'Annotation_Projects/vs-seg-test-20260923/rtutils-dicom/case_203/T1'
HUB = Path.home()/'.cache/huggingface/hub'
ENCODER = HUB/'models--mlinslab--neurovfm-encoder/snapshots/d5194fc70a162185f8ef062e362bd522a35312a9/pytorch_model.bin'
HEAD = HUB/'models--mlinslab--neurovfm-dx-mri/snapshots/628b661744482e528374d9c9ef1b54aded3d4c6e/pytorch_model.bin'
WHEEL = ROOT/'Annotation_Projects/neurovfm-static-20260923/dependency-source/positional_encodings-6.0.3-py3-none-any.whl'
PATCH = (4, 16, 16)


class ProbeRejected(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise ProbeRejected(code)


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest()


def array_digest(array):
    import numpy as np
    return hashlib.sha256(np.ascontiguousarray(array).tobytes()).hexdigest()


def validate_headers(headers, expected):
    require(bool(headers), 'empty_source')
    for field in ('PatientID', 'StudyInstanceUID', 'SeriesInstanceUID', 'FrameOfReferenceUID'):
        require(bool(expected[field]) and all(str(getattr(d, field, '')) == expected[field]
                                              for d in headers), 'source_identity_' + field)
    sops = [str(getattr(d, 'SOPInstanceUID', '')) for d in headers]
    require(all(sops) and len(set(sops)) == len(sops), 'source_sop_identity')


def physical_affine(image):
    import numpy as np
    affine = np.eye(4)
    affine[:3, :3] = np.asarray(image.GetDirection()).reshape(3, 3) @ np.diag(image.GetSpacing())
    affine[:3, 3] = image.GetOrigin()
    return affine


def verify_loaded_lattice(source_affine, loaded_affine, shape_zyx):
    import itertools

    import numpy as np
    require(np.asarray(loaded_affine).shape == (4, 4) and np.isfinite(loaded_affine).all(), 'invalid_loaded_affine')
    corners = np.array([(*c, 1) for c in itertools.product(*[(0, int(n)-1) for n in shape_zyx[::-1]])])
    errors = np.linalg.norm((corners @ (source_affine-loaded_affine).T)[:, :3], axis=1)
    require(bool((errors <= .001).all()), 'loaded_patient_lattice_mismatch')
    return float(errors.max())


def token_partition(mask_zyx, source_affine, processed_affine, processed_size_xyz, view, coords):
    """Assign source candidate voxel centres to retained patch footprints.

    Patch cells cover voxel indices [-.5, size-.5). No inverse mask claim is made.
    """
    import numpy as np
    mask = np.asarray(mask_zyx)
    require(mask.ndim == 3 and mask.dtype == np.uint8 and np.isin(mask, (0, 1)).all(), 'invalid_mask')
    require(bool(mask.any()), 'empty_mask')
    for a in (source_affine, processed_affine):
        a = np.asarray(a)
        require(a.shape == (4, 4) and np.isfinite(a).all() and np.allclose(a[3], [0, 0, 0, 1]), 'invalid_transform')
        require(abs(np.linalg.det(a[:3, :3])) > 1e-9, 'singular_transform')
    require(view in (0, 1, 2), 'invalid_view')
    coords = np.asarray(coords)
    require(coords.ndim == 2 and coords.shape[1] == 3 and np.issubdtype(coords.dtype, np.integer), 'invalid_token_coords')
    require(len({tuple(c) for c in coords}) == len(coords), 'duplicate_token_coords')
    # Transform source native XYZ centres through LPS into official cropped XYZ.
    source_xyz = np.argwhere(mask)[:, ::-1]
    mapping = np.linalg.solve(processed_affine, source_affine)
    mapped = np.c_[source_xyz, np.ones(len(source_xyz))] @ mapping.T
    xyz = mapped[:, :3]
    size = np.asarray(processed_size_xyz)
    require(size.shape == (3,) and np.all(size > 0), 'invalid_processed_size')
    require(bool(((xyz >= -.5) & (xyz < size-.5)).all()), 'candidate_outside_official_crop')
    # Official transpose_to_dhw operates on ZYX with one explicit permutation.
    permutation = ((0, 1, 2), (1, 0, 2), (2, 1, 0))[view]
    dhw = xyz[:, ::-1][:, permutation]
    volume_dhw = size[::-1][list(permutation)]
    require(bool((volume_dhw % PATCH == 0).all()), 'patch_grid_not_integral')
    require(bool(((coords >= 0) & (coords < volume_dhw // PATCH)).all()), 'token_coords_outside_grid')
    footprints = {tuple(c) for c in np.floor((dhw+.5)/PATCH).astype(int)}
    lesion = np.array([i for i, c in enumerate(coords) if tuple(c) in footprints], dtype=int)
    require(len(lesion) > 0, 'no_candidate_token_intersection')
    # Predeclared control: first lexicographic retained tokens outside ALL lesion footprints.
    controls = sorted((i for i, c in enumerate(coords) if tuple(c) not in footprints), key=lambda i: tuple(coords[i]))
    require(len(controls) >= len(lesion), 'insufficient_control_tokens')
    control = np.asarray(controls[:len(lesion)], dtype=int)
    validate_groups(lesion, control)
    rounding_error = np.linalg.norm((xyz-np.rint(xyz)) @ np.asarray(processed_affine)[:3, :3].T, axis=1)
    max_error_bound = .5 * np.linalg.norm(np.asarray(processed_affine)[:3, :3], axis=0).sum()
    require(float(rounding_error.max()) <= max_error_bound + 1e-6, 'assignment_error_bound_exceeded')
    return lesion, control, {'source_candidate_voxels': len(source_xyz), 'retained_tokens': len(coords),
        'candidate_footprints_before_background_filter': len(footprints), 'lesion_tokens': len(lesion),
        'control_tokens': len(control), 'token_patch_dhw': list(PATCH), 'official_view': int(view),
        'processed_size_xyz': size.tolist(), 'source_to_processed_index_matrix': mapping.tolist(),
        'max_centre_rounding_error_mm': float(rounding_error.max()),
        'conservative_rounding_error_bound_mm': float(max_error_bound),
        'candidate_tokens_dropped_by_background_filter': len(footprints)-len(lesion),
        'voxelwise_inverse_available': False, 'assignment': 'SOURCE_VOXEL_CENTRES_TO_PATCH_CELLS',
        'control_policy': 'FIRST_LEXICOGRAPHIC_RETAINED_NONOVERLAPPING_EQUAL_COUNT',
        'control_is_clinically_normal': 'UNVERIFIED'}


def validate_groups(lesion, control):
    require(len(lesion) > 0 and len(lesion) == len(control), 'invalid_group_sizes')
    require(len(set(lesion)) == len(lesion) and len(set(control)) == len(control), 'duplicate_group_indices')
    require(not set(lesion) & set(control), 'control_overlap')


def read_source_limited(path, worker_counts):
    """Limit only this research call; preserve the product reader implementation."""
    from unittest.mock import patch

    import study_data

    original_pool = study_data.ThreadPoolExecutor
    def limited_pool(*args, **kwargs):
        requested = kwargs.get('max_workers', 4)
        require(not args and isinstance(requested, int) and requested > 0, 'unsupported_reader_pool_call')
        kwargs['max_workers'] = min(requested, 4)
        worker_counts.append(kwargs['max_workers'])
        return original_pool(**kwargs)
    with patch.object(study_data, 'ThreadPoolExecutor', side_effect=limited_pool):
        return study_data.read_series_directory(path)


def validated_candidate(reader_workers=None):
    import numpy as np
    import pydicom

    from tumor_model_admission import default_vs_t1_candidate_identity_provider
    from vs_seg_t1_adapter import prepare_vs_t1_image
    from vs_seg_t1_worker import load_bound_candidate_npz

    require(digest(CANDIDATE) == CANDIDATE_SHA, 'candidate_sha_mismatch')
    counts = reader_workers if reader_workers is not None else []
    series_set = read_source_limited(str(DICOM), counts).series
    require(bool(counts) and max(counts) <= 4, 'reader_worker_limit_not_proven')
    require(len(series_set) == 1, 'source_series_count')
    series = series_set[0]
    identity = default_vs_t1_candidate_identity_provider(series)
    require(identity is not None, 'candidate_identity_provider_rejected')
    card, request = identity
    # The provider verifies the frozen pairing manifest incl. FoR; explicitly
    # require every file to share its first verified source identity as well.
    expected = {f: str(getattr(series.datasets[0], f, '')) for f in
                ('PatientID', 'StudyInstanceUID', 'SeriesInstanceUID', 'FrameOfReferenceUID')}
    require(expected['PatientID'] == CASE, 'wrong_fixed_case')
    headers = [pydicom.dcmread(p, stop_before_pixels=True) for p in sorted(DICOM.glob('*.dcm'))]
    validate_headers(headers, expected)
    prepared = prepare_vs_t1_image(request, series)  # preprocessing only, never KCL forward
    candidate = load_bound_candidate_npz(CANDIDATE, card, series, request=request, prepared=prepared)
    require(candidate.type_status == 'unknown' and candidate.candidate_origin == 'attested_vs_t1_worker', 'candidate_origin_or_type')
    require(not candidate.mask_zyx.flags.writeable, 'candidate_not_readonly')
    require(np.count_nonzero(candidate.mask_zyx) == 8449, 'candidate_foreground_changed')
    return series, candidate


def child(work):
    for name in ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS',
                 'ITK_GLOBAL_DEFAULT_NUMBER_OF_THREADS', 'NUMEXPR_NUM_THREADS'):
        os.environ[name] = '4'
    result = {'case': CASE, 'status': 'STOPPED_BEFORE_FORWARD', 'type_status': 'unknown',
              'forward_completed': False, 'new_kcl_forward': False, 'training': False}
    try:
        deadline = time.monotonic()+900
        while not (work/'permit').is_file():
            require(time.monotonic() < deadline, 'monitor_permit_missing')
            time.sleep(.02)
        from neurovfm_static_audit import audit
        contract = audit(ENCODER, HEAD, SOURCE)
        require(contract['all_checks_passed'], 'model_asset_audit_failed')
        reader_workers = []
        series, candidate = validated_candidate(reader_workers)
        result['reader_workers_created'] = reader_workers
        from unittest.mock import patch

        import torch
        from neurovfm_cpu_encoder_probe import _build_cpu_class
        from neurovfm_real_input_technical_probe import _load_official_preprocessor

        torch.set_num_threads(4); torch.set_num_interop_threads(1)
        preprocessor_class, normalization_class = _load_official_preprocessor(SOURCE)
        io_module = sys.modules['neurovfm.data.io']
        pp_module = sys.modules['neurovfm.pipelines.preprocessor']
        raw_load, raw_preprocess, raw_prepare = io_module.load_dicom_file, io_module.preprocess_image, pp_module.prepare_for_inference
        trace = {}
        def observe_load(*args, **kwargs):
            image = raw_load(*args, **kwargs)
            require(image is not None, 'official_source_load_failed')
            require(tuple(reversed(image.GetSize())) == tuple(series.volume.shape), 'official_source_shape_mismatch')
            trace['loaded_error_mm'] = verify_loaded_lattice(series.affine, physical_affine(image), series.volume.shape)
            return image
        def observe_preprocess(*args, **kwargs):
            image = raw_preprocess(*args, **kwargs)
            trace['processed_affine'] = physical_affine(image)
            trace['processed_size_xyz'] = image.GetSize()
            return image
        def observe_prepare(*args, **kwargs):
            data = raw_prepare(*args, **kwargs)
            require(data is not None, 'official_array_preparation_failed')
            trace['view'] = data[2]
            return data
        with patch.object(io_module, 'load_dicom_file', side_effect=observe_load), \
             patch.object(io_module, 'preprocess_image', side_effect=observe_preprocess), \
             patch.object(pp_module, 'prepare_for_inference', side_effect=observe_prepare):
            batch = preprocessor_class().load_study([DICOM], modality='mri')
        coords = batch['coords'].numpy()
        lesion, control, mapping = token_partition(candidate.mask_zyx, series.affine,
            trace['processed_affine'], trace['processed_size_xyz'], trace['view'], coords)
        tokens = batch['img']
        require(batch['mode'] == ['mri'] and tokens.shape == (len(coords), 1024)
                and torch.isfinite(tokens).all(), 'invalid_official_batch')
        require(batch['series_cu_seqlens'].tolist() == [0, len(tokens)], 'invalid_series_boundaries')
        config = json.loads((ENCODER.parent/'config.json').read_text())
        normalize = normalization_class(custom_stats_list=config.get('normalization_stats'))
        normalized = normalize.normalize(tokens.clone(), batch['mode'], batch['path'],
                                        cu_seqlens=batch['series_cu_seqlens'], sizes=batch['size'])
        encoder = _build_cpu_class(SOURCE, WHEEL)(**config['params']).eval()
        encoder.load_state_dict(torch.load(ENCODER, map_location='cpu', weights_only=True, mmap=True), strict=True)
        (work/'forward-intent.json').write_text('{"attempt":1}\n')
        started = time.monotonic()
        with torch.inference_mode(), torch.autocast('cpu', dtype=torch.bfloat16):
            features = encoder(normalized, batch['coords'], cu_seqlens=batch['series_cu_seqlens'],
                               max_seqlen=batch['series_max_len'], use_flash_attn=False)
        require(features.shape == (len(coords), 768) and torch.isfinite(features).all(), 'invalid_encoder_features')
        a, b = features[lesion].float().mean(0), features[control].float().mean(0)
        require(a.norm() > 0 and b.norm() > 0, 'zero_pooled_embedding')
        cosine = float(torch.nn.functional.cosine_similarity(a, b, dim=0))
        l2 = float(torch.linalg.vector_norm(a-b))
        result.update(status='TECHNICAL_FEATURE_PROBE_COMPLETED', forward_completed=True,
            forward_seconds=time.monotonic()-started,
            model={'source_commit': contract['source']['commit'], 'encoder_sha256': contract['encoder']['sha256'],
                   'mri_head_sha256_verified_not_run': contract['diagnostic']['sha256'], 'threads': torch.get_num_threads(),
                   'cpu_operator_equivalence_to_official_gpu': 'UNPROVEN'},
            candidate_sha256=CANDIDATE_SHA, mask_sha256=array_digest(candidate.mask_zyx),
            source_geometry_sha256=array_digest(series.affine), processed_geometry_sha256=array_digest(trace['processed_affine']),
            source_to_official_loaded_max_corner_error_mm=trace['loaded_error_mm'],
            mapping=mapping, token_coordinates_sha256=array_digest(coords),
            lesion_token_indices=lesion.tolist(), control_token_indices=control.tolist(),
            embeddings={'shape': list(features.shape), 'finite': True,
                        'all_features_sha256': array_digest(features.float().numpy()),
                        'lesion_mean_sha256': array_digest(a.numpy()), 'control_mean_sha256': array_digest(b.numpy())},
            predefined_metrics={'cosine_between_pooled_means': cosine, 'euclidean_between_pooled_means': l2},
            limitations=['Single technical development case, not classification validation',
                         'Features have whole-series self-attention context',
                         'Control tokens are not clinically adjudicated normal tissue',
                         'Patch pooling is irreversible; no voxelwise classification',
                         'No trained or calibrated lesion-type head; type remains unknown'])
    except Exception as exc:
        result.update(error_type=type(exc).__name__)
        if isinstance(exc, ProbeRejected):
            result['failure_code'] = str(exc)
    with (work/'result.json').open('x') as f:
        json.dump(result, f, indent=2, allow_nan=False)
    return 0


def parent(output):
    require(not output.exists() and not output.is_symlink(), 'output_exists')
    require(not output.parent.exists(), 'output_run_directory_exists')
    output.parent.mkdir()
    from remind_mr_input_preflight import supervise
    work = Path(tempfile.mkdtemp(prefix='worker-', dir=output.parent))
    command = [sys.executable, str(Path(__file__).resolve()), '--child-work', str(work)]
    resources = supervise(command, work, timeout=900, rss_limit=12*1024**3)
    result = {'case': CASE, 'type_status': 'unknown', 'status': resources['status'],
              'forward_completed': False, 'resources': resources,
              'forward_attempt_intent_recorded': (work/'forward-intent.json').exists()}
    if resources['status'] == 'COMPLETED' and (work/'result.json').is_file():
        result.update(json.loads((work/'result.json').read_text()))
    if (work/'child.log').is_file():
        with (output.parent/'child.log').open('xb') as dest:
            dest.write((work/'child.log').read_bytes())
    if resources['cleanup_confirmed']:
        try:
            shutil.rmtree(work)
            result['temporary_files_removed'] = True
        except OSError:
            result.update(status='STOP_CLEANUP', temporary_files_removed=False)
    result['implementation_sha256'] = {name: digest(ROOT/name) for name in (
        'experiments/neurovfm_lesion_feature_probe.py', 'tests/test_neurovfm_lesion_feature_probe.py',
        'experiments/neurovfm_cpu_encoder_probe.py', 'experiments/neurovfm_real_input_technical_probe.py',
        'experiments/neurovfm_static_audit.py', 'experiments/remind_mr_input_preflight.py')}
    with output.open('x') as f:
        json.dump(result, f, indent=2, allow_nan=False)
    print(json.dumps({k: result[k] for k in ('case', 'status', 'type_status', 'forward_completed')}))
    return 0 if result['forward_completed'] and result['status'] == 'TECHNICAL_FEATURE_PROBE_COMPLETED' else 1


def reader_preflight(output):
    """Two source reads, byte-level comparison; no model or feature recomputation."""
    from unittest.mock import patch

    import numpy as np

    import study_data
    from tumor_model_admission import default_vs_t1_candidate_identity_provider

    require(not output.exists() and not output.is_symlink(), 'output_exists')
    require(not output.parent.exists(), 'output_run_directory_exists')
    previous_path = ROOT/'Annotation_Projects/neurovfm-lesion-203-20261101/report.json'
    previous_sha = '1ff661f2621f9a250afab433822622956e401799feb1b6b6fb5273028725e9db'
    require(digest(previous_path) == previous_sha, 'previous_run_receipt_mismatch')
    previous = json.loads(previous_path.read_text())
    original_pool = study_data.ThreadPoolExecutor
    baseline_workers, limited_workers = [], []
    def observed_pool(*args, **kwargs):
        baseline_workers.append(kwargs['max_workers'])
        return original_pool(*args, **kwargs)
    with patch.object(study_data, 'ThreadPoolExecutor', side_effect=observed_pool):
        baseline = study_data.read_series_directory(str(DICOM)).series
    require(len(baseline) == 1, 'baseline_source_count')
    baseline = baseline[0]
    series, candidate = validated_candidate(limited_workers)
    require(max(limited_workers) <= 4, 'reader_worker_limit_not_proven')
    require(series.volume.dtype == baseline.volume.dtype and np.array_equal(series.volume, baseline.volume), 'reader_pixels_changed')
    require(np.array_equal(series.affine, baseline.affine), 'reader_affine_changed')
    require(len(series.datasets) == len(baseline.datasets)
            and all(a == b for a, b in zip(series.datasets, baseline.datasets, strict=True)), 'reader_datasets_changed')
    require(series.source_binding == baseline.source_binding
            and series.geometry_binding == baseline.geometry_binding, 'reader_binding_changed')
    identity = default_vs_t1_candidate_identity_provider(baseline)
    require(identity is not None and identity[1].source_binding == candidate.source_binding, 'baseline_candidate_binding_changed')
    require(array_digest(candidate.mask_zyx) == previous['mask_sha256'], 'previous_candidate_mask_changed')
    require(array_digest(series.affine) == previous['source_geometry_sha256'], 'previous_source_geometry_changed')
    binding_digest = hashlib.sha256(json.dumps(candidate.source_binding_dict, sort_keys=True).encode()).hexdigest()
    report = {'case': CASE, 'status': 'READER_EQUIVALENCE_ONLY', 'type_status': 'unknown',
              'baseline_reader_workers_created': baseline_workers, 'limited_reader_workers_created': limited_workers,
              'source_frames': len(series.datasets), 'source_shape_zyx': list(series.volume.shape),
              'source_array_sha256': array_digest(series.volume), 'source_affine_sha256': array_digest(series.affine),
              'candidate_sha256': digest(CANDIDATE), 'mask_sha256': array_digest(candidate.mask_zyx),
              'source_binding_sha256': binding_digest,
              'source_pixels_affine_headers_order_and_binding_equal': True,
              'previous_run_sha256': previous_sha, 'previous_run_thread_contract_passed': False,
              'new_forward_intent': False, 'model_forward_executed': False,
              'torch_loaded_in_this_process': 'torch' in sys.modules,
              'controlled_pool_limit': 4, 'whole_process_os_thread_peak': 'UNMEASURED',
              'model_thread_configuration_not_executed': {'torch_compute': 4, 'torch_interop': 1,
                  'BLAS_ITK_environment_target': 4},
              'implementation_sha256': {name: digest(ROOT/name) for name in (
                  'experiments/neurovfm_lesion_feature_probe.py', 'tests/test_neurovfm_lesion_feature_probe.py', 'study_data.py')}}
    output.parent.mkdir()
    with output.open('x') as f:
        json.dump(report, f, indent=2)
    print(json.dumps({k: report[k] for k in ('status', 'baseline_reader_workers_created',
          'limited_reader_workers_created', 'source_frames', 'model_forward_executed')}))
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--case', choices=[CASE], default=CASE)
    p.add_argument('--output', type=Path)
    p.add_argument('--reader-preflight-only', action='store_true')
    p.add_argument('--child-work', type=Path, help=argparse.SUPPRESS)
    args = p.parse_args()
    if args.child_work:
        return child(args.child_work)
    require(args.output is not None, 'output_required')
    return reader_preflight(args.output) if args.reader_preflight_only else parent(args.output)


if __name__ == '__main__':
    raise SystemExit(main())
