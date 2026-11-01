"""Fixed VS004–018 source references and zero-forward inputs, serial/no retries.

VS004 is an immutable reviewed cache, never another image/preprocessing job.
The remaining fourteen clinical reference components are not tumor predictions.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for folder in (str(ROOT), str(ROOT/'experiments')):
    if folder not in sys.path: sys.path.insert(0, folder)

import p5_expert_target_features as feature
import p5_expert_target_input as target
import p5_vs_target_alias_evidence as alias
from neurovfm_lesion_feature_probe import digest

CASES = tuple(f'VS-SEG-{i:03}' for i in range(4, 19))
NEW_CASES = CASES[1:]
PINS = {'inputs': target.INPUT_SHA, 'original_registry': alias.ORIGINAL_REGISTRY_SHA,
        'registry': 'cdda08f01b81f718ffb98f26572fd8309c67bdba64586f9ea5eab8bb3586cbdb',
        'author': '37b1ed78daf2ece2adcac3a5f86de2e0a490b70d1a84d47a4341421a1d9eebb1'}
CACHE_DIR = ROOT/'Annotation_Projects/p5-expert-target-vs004-20261101'
COHORT_SHA = '616f3ba2bbeedaf50d7f8ee27c4dd453eea32436111a1849195a2fdb2473c218'
SCOPE = {'encoder_constructed': False, 'head_constructed': False, 'weight_loads': 0,
         'forward_intents': 0, 'encoder_forwards': 0, 'fit_runs': 0, 'type_status': 'unknown',
         'pathology_confirmed_for_region': False, 'usable_for_training': False,
         'real_fit_allowed': False, 'lesion_type_admission': False, 'model_execution_allowed': False}
IMPL = ('experiments/p5_vs_reference_input_batch.py', 'tests/test_p5_vs_reference_input_batch.py',
        'experiments/p5_vs_target_alias_evidence.py', 'experiments/p5_expert_target_input.py',
        'experiments/p5_expert_target_features.py', 'experiments/neurovfm_lesion_feature_probe.py',
        'experiments/neurovfm_real_input_technical_probe.py', 'experiments/remind_mr_input_preflight.py',
        'study_data.py', 'dicom_geometry.py', 'vs_seg_t1_adapter.py')


class BatchRejected(ValueError):
    pass


def require(ok, code):
    if not ok: raise BatchRejected(code)


def write_json(path, value):
    raw = json.dumps(value, sort_keys=True, indent=2, allow_nan=False).encode()
    with Path(path).open('xb') as stream: stream.write(raw)
    return target.sha(raw)


def checkpoint(work, state):
    raw = json.dumps(state, sort_keys=True, allow_nan=False).encode()
    require(len(raw) <= 2*1024**2, 'checkpoint_limit')
    with (work/'stage.tmp').open('wb') as stream: stream.write(raw)
    os.replace(work/'stage.tmp', work/'stage.json')


def load_contract(paths, pins):
    require(set(paths) == set(pins) == set(PINS) and pins == PINS, 'external_contract_pins')
    inputs, index = target.source_inputs(paths['inputs'], pins['inputs'])
    original_raw = target.snapshot(paths['original_registry'], pins['original_registry'], 2*1024**2)
    original = json.loads(original_raw); registry = target.json_pin(paths['registry'], pins['registry'])
    proof = alias.load_package(paths['author'], pins['author'])
    require(original.get('schema') == target.LABEL_SCHEMA and registry.get('schema') == alias.REGISTRY_SCHEMA
            and registry.get('original_registry_sha256') == pins['original_registry']
            and registry.get('author_package_sha256') == pins['author']
            and registry.get('proposal_only') is True and registry.get('model_execution_allowed') is False,
            'registry_source_inheritance')
    require(len(inputs['records']) == len(original['entries']) == len(registry['entries']) == 45
            and set(original['entries']) == set(registry['entries']) == {r['patient_id'] for r in inputs['records']}, 'fixed_45_members')
    changed = sorted(k for k in original['entries'] if original['entries'][k] != registry['entries'][k])
    require(changed == ['VS-SEG-'+v for v in sorted(alias.CASES)], 'registry_changed_outside_three')
    cohort = feature.pinned_json(ROOT/'Annotation_Projects/classification-prototype-45/cohort.json', COHORT_SHA)
    require({(r['patient_id'], r['split'], r['target_label']) for r in inputs['records']} ==
            {(r['patient_id'], r['split'], r['label']) for r in cohort['records']}, 'patient_split_label_changed')
    records = {r['patient_id']: r for r in inputs['records'] if r['patient_id'] in CASES}
    require(set(records) == set(CASES) and all(records[c]['split'] == ('train' if c <= 'VS-SEG-013' else 'validation')
            for c in CASES), 'fixed_vs_splits')
    return {'paths': {k: str(Path(v).resolve()) for k, v in paths.items()}, 'pins': dict(pins),
            'records': records, 'index': index, 'original_raw': original_raw,
            'original': original, 'registry': registry, 'author': proof}


def qualify(contract, patient, witness, headers, rt):
    require(patient in CASES and witness == contract['original']['entries'][patient]['bindings']
            and witness['patient_id'] == patient and witness['split'] == contract['records'][patient]['split'],
            'trusted_source_witness_changed')
    entry = contract['registry']['entries'][patient]
    if patient[-3:] in alias.CASES:
        result = alias.qualify_alias(entry, witness, headers, rt, contract['author'],
                                    original_registry_snapshot=contract['original_raw'])
        require(result['development_component_qualified'] is True, 'clinical_alias_not_admitted')
    else:
        result = target.qualify_label(entry, witness)
        require(result['status'] == 'DEVELOPMENT_LABEL_COMPONENT_QUALIFIED', 'clinical_tv_not_admitted')
    return result


def cached004(contract):
    require(contract['registry']['entries'][CASES[0]] == contract['original']['entries'][CASES[0]], 'cache_registry_inheritance_changed')
    paths = {'preflight': CACHE_DIR/'report.json', 'registry': CACHE_DIR/'label-registry.json',
             'reference': CACHE_DIR/'source-grid-reference.npz', 'inputs': Path(contract['paths']['inputs'])}
    cached = feature.load_context(paths, feature.PINS)
    require(cached['report']['source_witness'] == contract['original']['entries'][CASES[0]]['bindings'], 'cache_source_witness_changed')
    return dict(SCOPE, case=CASES[0], split=contract['records'][CASES[0]]['split'],
        status='CACHED_REVIEWED_INPUT_REUSED', new_attempted=False, new_completed=False,
        cache_report_sha256=feature.PINS['preflight'], cache_reference_sha256=feature.PINS['reference'],
        reference_artifact=cached['report']['reference_artifact'], prepared=cached['report']['prepared'],
        bound_original_registry_sha256=feature.PINS['registry'],
        reviewed_registry_inheritance_sha256=contract['pins']['registry'],
        cache_scope='PREVIOUSLY_REVIEWED_INPUT_NOT_NEW_PREPARATION_OR_FORWARD')


def validate_prepared(prepared, mask_voxels):
    coverage = prepared['support_coverage']; recovery = prepared['recovery']
    count = recovery['recovered_tokens']; c = coverage['support_patch_count']
    require(type(count) is int and 0 < count <= 512 and type(c) is int and c > 0
        and coverage['independent_oracle_aabb_patch_count'] == c
        and coverage['oracle_support_complete'] is True and coverage['raw_support_clipped'] is False
        and coverage['conservative_extra_beyond_oracle'] == 0
        and coverage['source_voxels'] == mask_voxels and coverage['source_corners_checked'] == 8*mask_voxels,
        'coverage_or_token_budget')
    for value, bound in ((coverage['oracle_max_physical_error_mm'], 1e-7),
                         (coverage['maximum_outward_corner_displacement_mm'], 1e-6),
                         (prepared['source_loaded_corner_error_mm'], .001)):
        require(isinstance(value, (int, float)) and math.isfinite(value) and 0 <= value <= bound, 'physical_error_budget')
    require(recovery['all_candidate_footprints'] == c and recovery['all_candidate_footprints_covered'] is True
            and recovery['default_patch_values_bit_identical'] is True, 'reference_token_or_default_values_changed')
    a, b = prepared['reference_token_indices'], prepared['control_token_indices']
    require(all(isinstance(v, list) and len(v) == c and len(set(v)) == c
        and all(type(i) is int and 0 <= i < count for i in v) for v in (a, b)) and not set(a) & set(b), 'reference_control_indices')
    require(all(isinstance(prepared[k], str) and len(prepared[k]) == 64
        and all(v in '0123456789abcdef' for v in prepared[k])
        for k in ('token_coordinates_sha256', 'selected_patch_values_sha256')), 'prepared_value_digest')


def initial_card(patient, split):
    return dict(SCOPE, case=patient, split=split, status='NOT_RUN', stage='WAIT_MONITOR',
        origin='REAL_LOCAL_INPUT_PREPARATION',
        source_snapshot='NOT_RUN', label_qualification='NOT_RUN', source_grid='NOT_RUN',
        reference_generation='NOT_RUN', reference_save='NOT_RUN', preparation='NOT_RUN',
        new_attempted=False, new_completed=False, safe_input_ready=False)


def validate_source_binding(source):
    """The product identity includes decoded-pixel fingerprints, not just SOPs."""
    import numpy as np
    require(set(source) == {'schema', 'study_uid', 'series_uid', 'shape', 'array_order',
            'modality', 'unit', 'frames', 'digest'} and source['schema'] == 'dicom-source-v1'
        and isinstance(source['shape'], list) and len(source['shape']) == 3
        and all(type(v) is int and v > 0 for v in source['shape'])
        and len(source['frames']) == source['shape'][0]
        and source['array_order'] == 'zyx' and source['modality'] == 'MR' and source['unit'] == 'stored'
        and source['digest'] == target.jd({k: v for k, v in source.items() if k != 'digest'}),
        'source_binding_schema')
    for frame in source['frames']:
        require(set(frame) == {'sop', 'dtype', 'pixels', 'rescale'} and frame['rescale'] is None
            and isinstance(frame['pixels'], str) and len(frame['pixels']) == 64
            and all(c in '0123456789abcdef' for c in frame['pixels'])
            and isinstance(frame['sop'], str) and bool(frame['sop']) and isinstance(frame['dtype'], str),
            'source_frame_pixel_identity')
        dtype = np.dtype(frame['dtype'])
        require(dtype.kind in 'iuf' and dtype.fields is None and dtype.subdtype is None
            and dtype.str == frame['dtype'], 'source_frame_numeric_dtype')


def record_failure(state, exc):
    state.update(status='STOP_CANCELLED' if isinstance(exc, KeyboardInterrupt) else 'FAILED_INPUT',
        failure_stage=state['stage'], error_type=type(exc).__name__,
        failure_code=str(exc) if isinstance(exc, (BatchRejected, target.TargetRejected)) else 'reference_input_exception',
        safe_input_ready=False)
    for key, value in list(state.items()):
        if value == 'RUNNING': state[key] = 'FAILED'


def prepare_one(contract, patient, work, state, *, reader=None, prepare=None, protocol_simulation=False):
    import numpy as np
    import pydicom
    from neurovfm_lesion_feature_probe import read_source_limited

    from vs_seg_t1_adapter import _identity_mr_rescale_digest
    require(patient in NEW_CASES, 'fixed_new_case_required_no_cached_rerun')
    if protocol_simulation: state['origin'] = 'PROTOCOL_SIMULATION'
    state.update(stage='SOURCE_SNAPSHOT', source_snapshot='RUNNING', new_attempted=True)
    checkpoint(work, state)
    witness, headers, rt, images = target.header_witness(contract['records'][patient], contract['index'])
    state.update(source_snapshot='PASS', stage='LABEL_QUALIFICATION', label_qualification='RUNNING')
    checkpoint(work, state)
    state['label_qualification'] = qualify(contract, patient, witness, headers, rt)
    state.update(source_witness=witness, stage='SOURCE_GRID', source_grid='RUNNING')
    checkpoint(work, state)
    folder = work/'mr'; folder.mkdir()
    for i, raw in enumerate(images.values()):
        path = folder/f'{i:04}.dcm'
        # Archive members are already pinned; writing private names cannot
        # introduce ZIP traversal or reinterpret the selected MR identity.
        with path.open('xb') as stream: stream.write(raw)
        path.chmod(0o600)
    counts = []; volumes = (reader or read_source_limited)(str(folder), counts).series
    require(len(volumes) == 1 and counts and max(counts) <= 4, 'single_source_or_reader_budget')
    series = volumes[0]
    require(series.affine is not None and series.source_binding is not None and series.geometry_binding is not None,
            'actual_product_grid_not_bound')
    bound = series.source_binding
    validate_source_binding(bound)
    require(bound.get('schema') == 'dicom-source-v1' and bound.get('study_uid') == str(series.datasets[0].StudyInstanceUID)
        and bound.get('series_uid') == str(series.datasets[0].SeriesInstanceUID)
        and bound.get('shape') == list(series.volume.shape) and bound.get('array_order') == 'zyx'
        and bound.get('modality') == 'MR' and bound.get('unit') == 'stored'
        and [v['sop'] for v in bound['frames']] == [str(d.SOPInstanceUID) for d in series.datasets]
        and bound.get('digest') == target.jd({k: v for k, v in bound.items() if k != 'digest'}), 'product_source_binding_changed')
    require(np.asarray(series.affine).shape == (4, 4) and np.isfinite(series.affine).all()
            and series.volume.ndim == 3 and np.isfinite(series.volume).all(), 'actual_product_values_or_affine_invalid')
    rebuilt = target.bind_headers(series.datasets, rt, patient, witness['target_roi_name'])
    require(all(witness.get(k) == v for k, v in rebuilt.items()), 'product_source_header_witness_changed')
    # The reader must still expose the same dataset metadata, not a volume
    # silently moved to a shape-compatible patient or frame.
    require(all(isinstance(d, pydicom.dataset.Dataset) for d in series.datasets), 'product_source_dataset_type')
    rescale = _identity_mr_rescale_digest(series)
    grid = [{'sop': str(h.SOPInstanceUID), 'iop': list(map(float, h.ImageOrientationPatient)),
             'ipp': list(map(float, h.ImagePositionPatient)), 'spacing': list(map(float, h.PixelSpacing)),
             'shape': [int(h.Rows), int(h.Columns)]} for h in series.datasets]
    identities = {k: str(getattr(series.datasets[0], k)) for k in
                  ('PatientID', 'StudyInstanceUID', 'SeriesInstanceUID', 'FrameOfReferenceUID')}
    state.update(source_grid='PASS', source_grid_evidence={'identities': identities, 'frames': grid,
        'source_binding': bound, 'geometry_binding': series.geometry_binding},
        rescale_identity_sha256=rescale, reader_worker_limits_requested=counts,
        stage='REFERENCE_RASTERIZATION', reference_generation='RUNNING', raster_progress={})
    checkpoint(work, state)
    mask, raster = target.rasterize(series, rt, witness, progress=state['raster_progress'])
    state.update(reference_generation='PASS', rasterization=raster, stage='REFERENCE_SAVE_RELOAD', reference_save='RUNNING')
    checkpoint(work, state)
    bindings = {'patient_id': patient, 'source_binding_sha256': target.jd(series.source_binding),
        'geometry_binding_sha256': target.jd(series.geometry_binding), 'source_witness_sha256': target.jd(witness),
        'reference_version': target.jd({'witness': witness, 'rasterizer': target.RASTER}),
        'registry_sha256': contract['pins']['registry'], 'original_registry_sha256': contract['pins']['original_registry'],
        'author_package_sha256': contract['pins']['author'], 'shape_zyx': list(mask.shape), 'label_tier': target.TIER}
    artifact = target.save_reference(work/'source-grid-reference.npz', mask, bindings)
    state.update(reference_save='PASS', reference_artifact=artifact, source_frames=len(series.datasets),
                 stage='OFFICIAL_INPUT_PREPARATION', preparation='RUNNING')
    checkpoint(work, state)
    prepared = (prepare or target.prepare_tokens)(series, mask, str(folder))
    validate_prepared(prepared, int(mask.sum()))
    state.update(preparation='PASS', prepared=prepared, stage='COMPLETE',
        status='PREPARED_PENDING_MONITORED_PERSISTENCE', new_completed=True)
    checkpoint(work, state)


def child(patient, work, paths, pins):
    state = initial_card(patient, 'train' if patient <= 'VS-SEG-013' else 'validation')
    try:
        deadline = time.monotonic()+900
        while not (work/'permit').exists():
            require(time.monotonic() < deadline, 'monitor_permit_missing'); time.sleep(.02)
        import torch
        torch.set_num_threads(4); torch.set_num_interop_threads(1)
        contract = load_contract(paths, pins)
        prepare_one(contract, patient, work, state)
    except (KeyboardInterrupt, Exception) as exc:
        record_failure(state, exc)
    write_json(work/'result.json', state)


def expected_reference_bindings(contract, patient, state):
    """Anchor worker evidence to the requested case, never to its own NPZ metadata.

    Rebuild grid identity from the externally pinned header witness without
    reopening original images or decoding/rasterizing them in the parent.
    This attests source identity/geometry; it is not an independent pixel decode.
    """
    import numpy as np
    from pydicom.dataset import Dataset

    from dicom_geometry import analyze_series, series_fingerprint
    from study_data import _source_affine
    witness = contract['original']['entries'][patient]['bindings']
    require(state.get('source_witness') == witness and witness['patient_id'] == patient
            and witness['split'] == contract['records'][patient]['split'], 'parent_source_witness')
    grid = state['source_grid_evidence']; ids = grid['identities']; frames = grid['frames']
    source, geometry = grid['source_binding'], grid['geometry_binding']
    validate_source_binding(source)
    require(ids.get('PatientID') == patient and target.jd(ids) == witness['source_identity_sha256']
        and len(frames) == witness['mr_frames']
        and target.jd(sorted(frames, key=lambda f: f['sop'])) == witness['source_header_geometry_sha256']
        and target.jd(sorted(f['sop'] for f in frames)) == witness['ordered_sop_set_sha256'], 'parent_pinned_header_grid')
    shape = [len(frames), *frames[0]['shape']]
    require(source.get('schema') == 'dicom-source-v1' and source.get('shape') == shape
        and source.get('study_uid') == ids['StudyInstanceUID'] and source.get('series_uid') == ids['SeriesInstanceUID']
        and source.get('array_order') == 'zyx' and source.get('modality') == 'MR' and source.get('unit') == 'stored'
        and source.get('digest') == target.jd({k: v for k, v in source.items() if k != 'digest'})
        and [f['sop'] for f in source['frames']] == [f['sop'] for f in frames], 'parent_product_source_binding')
    datasets = []
    for frame in frames:
        d = Dataset(); d.SOPInstanceUID = frame['sop']; d.SeriesInstanceUID = ids['SeriesInstanceUID']
        d.ImageOrientationPatient = frame['iop']; d.ImagePositionPatient = frame['ipp']
        d.PixelSpacing = frame['spacing']; d.Rows, d.Columns = frame['shape']; datasets.append(d)
    actual = analyze_series(datasets, frame_shape=tuple(shape[1:]))
    affine = _source_affine(datasets, actual)
    require(affine is not None and geometry.get('schema') == 'dicom-space-v1'
        and geometry.get('fingerprint') == series_fingerprint(datasets, shape)
        and np.asarray(geometry.get('affine_lps')).shape == (4, 4)
        and np.array_equal(affine, np.asarray(geometry['affine_lps'])), 'parent_product_geometry_binding')
    return {'patient_id': patient, 'source_binding_sha256': target.jd(source),
        'geometry_binding_sha256': target.jd(geometry), 'source_witness_sha256': target.jd(witness),
        'reference_version': target.jd({'witness': witness, 'rasterizer': target.RASTER}),
        'registry_sha256': contract['pins']['registry'], 'original_registry_sha256': contract['pins']['original_registry'],
        'author_package_sha256': contract['pins']['author'], 'shape_zyx': shape, 'label_tier': target.TIER}


def reference_snapshot(work, state, contract, patient):
    artifact = state.get('reference_artifact')
    if not artifact: return None
    expected = expected_reference_bindings(contract, patient, state)
    require(artifact.get('bindings') == expected and artifact.get('safe_roundtrip') is True, 'parent_reference_binding')
    raw = target.snapshot(work/'source-grid-reference.npz', artifact['file_sha256'], 256*1024**2)
    mask, meta = target.load_reference(work/'source-grid-reference.npz', artifact['file_sha256'], expected)
    require(meta['mask_sha256'] == artifact.get('mask_sha256'), 'parent_mask_digest')
    if state['status'] == 'PREPARED_PENDING_MONITORED_PERSISTENCE':
        require(state.get('stage') == 'COMPLETE' and state.get('new_completed') is True
            and all(state.get(k) == 'PASS' for k in ('source_snapshot', 'source_grid',
                    'reference_generation', 'reference_save', 'preparation'))
            and state.get('source_frames') == expected['shape_zyx'][0]
            and isinstance(state.get('label_qualification'), dict)
            and state['label_qualification'].get('status') in
                ('DEVELOPMENT_LABEL_COMPONENT_QUALIFIED', 'DEVELOPER_COMPONENT_SOURCE_LINK_VERIFIED'),
            'parent_incomplete_preparation_stages')
        require(state['rasterization']['reference_voxels'] == int(mask.sum()), 'parent_raster_count')
        validate_prepared(state['prepared'], int(mask.sum()))
    return raw


def run_case(contract, patient, destination, *, supervisor=None):
    from remind_mr_input_preflight import supervise
    require(patient in NEW_CASES and not destination.exists(), 'new_case_output_exists')
    destination.mkdir()
    write_json(destination/'attempt-reservation.json', {'case': patient, 'preparation_cap': 1, 'encoder_cap': 0})
    state = initial_card(patient, contract['records'][patient]['split'])
    work = Path(tempfile.mkdtemp(prefix='input-', dir=destination))
    command = [sys.executable, str(Path(__file__).resolve()), '--prepare-only', '--child-case', patient,
               '--child-work', str(work)]
    for key in PINS: command += ['--'+key.replace('_', '-'), contract['paths'][key], '--'+key.replace('_', '-')+'-sha256', contract['pins'][key]]
    try:
        resources = (supervisor or supervise)(command, work, timeout=900, rss_limit=12*1024**3)
    except (KeyboardInterrupt, Exception) as exc:
        resources = {'status': 'STOP_CANCELLED' if isinstance(exc, KeyboardInterrupt) else 'STOP_SUPERVISOR_EXCEPTION',
            'child_launched': None, 'cleanup_confirmed': False, 'sample_count': 0,
            'peak_group_rss_bytes': None, 'error_type': type(exc).__name__, 'cleanup_status': 'UNKNOWN_SUPERVISOR_DID_NOT_RETURN'}
    launched = resources.get('child_launched')
    state.update(new_attempted=launched, resources=resources)
    raw = None
    try:
        final_loaded = False
        for name in ('stage.json', 'result.json'):
            if (work/name).is_file():
                with (work/name).open('rb') as stream: data = stream.read(2*1024**2+1)
                require(len(data) <= 2*1024**2, 'worker_receipt_limit')
                progress = json.loads(data)
                require(progress.get('case') == patient and progress.get('split') == state['split'], 'worker_case_identity')
                require(progress.get('origin') in ('REAL_LOCAL_INPUT_PREPARATION', 'PROTOCOL_SIMULATION'), 'worker_origin')
                require(all(progress.get(k) == v for k, v in SCOPE.items()), 'worker_model_scope_changed')
                require(progress.get('safe_input_ready') is False and not any(k in progress for k in
                    ('resources', 'temporary_files_removed', 'new_success', 'stop_batch')), 'worker_claimed_parent_authority')
                state.update(progress); state['new_attempted'] = True
                if name == 'result.json': final_loaded = True
        if resources['status'] == 'COMPLETED' and not final_loaded:
            state.update(status='STOP_MISSING_FINAL_RECEIPT', failure_stage=state['stage'])
        if resources['cleanup_confirmed'] is True: raw = reference_snapshot(work, state, contract, patient)
    except (KeyboardInterrupt, Exception) as exc:
        record_failure(state, exc)
    try:
        if (work/'child.log').is_file(): shutil.copyfile(work/'child.log', destination/'child.log')
    except (KeyboardInterrupt, OSError) as exc:
        state.update(status='STOP_LOG_PERSISTENCE', error_type=type(exc).__name__)
    if resources['cleanup_confirmed'] is True:
        try: shutil.rmtree(work); state['temporary_files_removed'] = True
        except (KeyboardInterrupt, OSError):
            state.update(status='STOP_CLEANUP', temporary_files_removed=False, failure_stage='TEMPORARY_CLEANUP')
    else: state.update(status='STOP_CLEANUP', temporary_files_removed=False, failure_stage='PROCESS_GROUP_CLEANUP')
    if resources['status'] != 'COMPLETED':
        state.update(status=resources['status'], failure_stage=state.get('failure_stage', state['stage']))
        for key, value in list(state.items()):
            if value == 'RUNNING': state[key] = 'INTERRUPTED'
    normal = (resources['status'] == 'COMPLETED' and resources['cleanup_confirmed'] is True
        and state.get('temporary_files_removed') is True and resources.get('sample_count', 0) > 0
        and resources.get('peak_group_rss_bytes', 12*1024**3) < 12*1024**3)
    prepared = normal and state['status'] == 'PREPARED_PENDING_MONITORED_PERSISTENCE' and raw is not None
    if raw is not None and state.get('temporary_files_removed') is True:
        try:
            name = 'source-grid-reference.npz' if prepared else 'failed-input-reference-evidence.npz'
            path = destination/name
            with path.open('xb') as stream: stream.write(raw)
            artifact = state['reference_artifact']
            target.load_reference(path, artifact['file_sha256'], artifact['bindings'])
            artifact.update(persisted_and_reread=True, path=name,
                artifact_scope='PREPARED_REFERENCE_INPUT_NOT_MODEL_ADMISSION' if prepared else 'VERIFIED_REFERENCE_ONLY_PREPARATION_FAILED',
                usable_for_model_execution=False)
            if prepared:
                real = state['origin'] == 'REAL_LOCAL_INPUT_PREPARATION'
                state.update(status='TECHNICAL_REFERENCE_INPUT_PASS' if real else 'PROTOCOL_SIMULATION_INPUT_PASS',
                             safe_input_ready=real)
        except (KeyboardInterrupt, Exception) as exc: record_failure(state, exc)
    if state['status'] == 'PREPARED_PENDING_MONITORED_PERSISTENCE': state['status'] = 'STOP_PERSISTENCE'
    state['new_success'] = state['status'] == 'TECHNICAL_REFERENCE_INPUT_PASS'
    state['stop_batch'] = resources['status'] != 'COMPLETED' or not normal or state['status'].startswith('STOP_')
    write_json(destination/'report.json', state)
    return state


def summarize(cards):
    fresh = [c for c in cards if c['case'] in NEW_CASES]
    attempted = sum(c.get('new_attempted') is True for c in fresh)
    unknown = sum(c.get('new_attempted') is None for c in fresh)
    success = sum(c.get('new_success') is True for c in fresh)
    return {'total_cases': 15, 'cached_reused': sum(c['status'] == 'CACHED_REVIEWED_INPUT_REUSED' for c in cards),
        'new_planned': 14, 'new_attempted_known': attempted, 'new_attempted_unknown': unknown,
        'new_success': success, 'new_failed': attempted-success,
        'new_not_run': sum(c.get('new_attempted') is False for c in fresh)}


def run_batch(contract, output, *, case_runner=run_case, cache_reader=cached004, protocol_simulation=False):
    require(not output.parent.exists(), 'batch_output_exists')
    cache = cache_reader(contract)  # bad cache stops; it never falls back to MR work
    output.parent.mkdir()
    write_json(output.parent/'batch-reservation.json', {'new_cases': list(NEW_CASES), 'cached_case': CASES[0], 'attempt_cap_per_case': 1, **SCOPE})
    cards = [cache]+[initial_card(c, contract['records'][c]['split']) for c in NEW_CASES]
    stop = None
    for i, patient in enumerate(NEW_CASES, 1):
        try:
            cards[i] = case_runner(contract, patient, output.parent/patient)
            if cards[i]['stop_batch']: stop = cards[i]['status']; break
        except (KeyboardInterrupt, Exception) as exc:
            cards[i].update(status='STOP_BATCH_EXCEPTION', new_attempted=None, error_type=type(exc).__name__)
            stop = 'STOP_BATCH_EXCEPTION'; break
    summary = summarize(cards)
    report = dict(SCOPE, schema='MUI_VS_REFERENCE_INPUT_BATCH_V1', cards=cards, summary=summary,
        origin='PROTOCOL_SIMULATION' if protocol_simulation else 'REAL_LOCAL_INPUT_PREPARATION',
        status='BATCH_COMPLETED' if stop is None else 'BATCH_STOPPED', stop_reason=stop,
        pins=contract['pins'], real_three_class_fit_ready=False,
        implementation_sha256={n: digest(ROOT/n) for n in IMPL})
    write_json(output, report)
    print(json.dumps({'status': report['status'], **summary, 'encoder_forwards': 0}))
    return 0 if stop is None and summary['new_success'] == 14 else 1


def main():
    for key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS',
                'NUMEXPR_NUM_THREADS', 'ITK_GLOBAL_DEFAULT_NUMBER_OF_THREADS'): os.environ[key] = '4'
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--prepare-only', action='store_true', required=True)
    for name in PINS:
        flag = name.replace('_', '-')
        p.add_argument('--'+flag, type=Path, required=True); p.add_argument('--'+flag+'-sha256', required=True)
    p.add_argument('--output', type=Path)
    p.add_argument('--child-case', choices=NEW_CASES, help=argparse.SUPPRESS)
    p.add_argument('--child-work', type=Path, help=argparse.SUPPRESS)
    args = p.parse_args(); paths = {k: getattr(args, k) for k in PINS}; pins = {k: getattr(args, k+'_sha256') for k in PINS}
    if args.child_case:
        require(args.child_work is not None, 'child_work_required')
        return child(args.child_case, args.child_work, paths, pins)
    require(args.output is not None and args.child_work is None, 'output_required')
    return run_batch(load_contract(paths, pins), args.output)


if __name__ == '__main__':
    raise SystemExit(main())
