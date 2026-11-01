"""Fixed VS004 frozen-feature executor and request builder; no classifier or fit.

Building a request reads existing evidence/reference bytes only, never MR pixels
or checkpoint weights. Executing it requires a separately authorized explicit
CLI invocation. A CLI flag is an acknowledgement, not a permission boundary.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

import numpy as np

# Bootstrap only the script's known project directories, including its child.
_SCRIPT_ROOT = Path(__file__).resolve().parents[1]
for _entry in (str(_SCRIPT_ROOT), str(_SCRIPT_ROOT/'experiments')):
    if _entry not in sys.path: sys.path.insert(0, _entry)

import p5_expert_target_input as target
import p5_lesion_type_head as head
from neurovfm_lesion_feature_probe import ENCODER, SOURCE, WHEEL, array_digest, digest

ROOT = target.ROOT
CASE = target.CASE
REAL = 'REAL_FROZEN_ENCODER'
SIM = 'PROTOCOL_SIMULATION'
PINS = {
    'preflight': '5ed385d53ff1f1d4bd1db23c09c4d9e0fe2f38fbb6a992707ecf5a1abfe2624d',
    'registry': '0821417561cb13d4d1ed2e3842de50f7fa951552d7b191cd70392a62b1387457',
    'reference': '5b029f0e35784e405086b26a28dd90b505def36ec50da2756192d478058d9df7',
    'inputs': target.INPUT_SHA,
}
RESOURCE = {'cpu_threads_max': 4, 'interop_threads': 1, 'reader_workers_max': 4,
            'timeout_seconds': 900, 'rss_stop_bytes': 12*1024**3,
            'monitor': 'sampled_process_group_not_hard_limit', 'encoder_attempt_cap': 1,
            'head_attempt_cap': 0, 'fit_attempt_cap': 0, 'retry_cap': 0}
IMPL = ('experiments/p5_expert_target_features.py', 'tests/test_p5_expert_target_features.py',
        'experiments/p5_expert_target_input.py', 'experiments/neurovfm_lesion_feature_probe.py',
        'experiments/neurovfm_real_input_technical_probe.py', 'experiments/neurovfm_cpu_encoder_probe.py',
        'experiments/neurovfm_cpu_head_probe.py', 'experiments/neurovfm_static_audit.py',
        'experiments/remind_mr_input_preflight.py', 'experiments/p5_lesion_type_head.py',
        'p5_download_and_prep_vs15.py', 'study_data.py', 'dicom_geometry.py')
ARRAY_NAMES = {'features', 'coordinates', 'lesion_indices', 'control_indices'}
LIMIT = 8*1024**2


class FeatureRejected(ValueError):
    pass


def require(ok, code):
    if not ok:
        raise FeatureRejected(code)


def json_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def write_json(path, value):
    raw = json_bytes(value)
    with Path(path).open('xb') as stream:
        stream.write(raw)
    return target.sha(raw)


def checkpoint(work, state):
    """Atomic last-known stage, independent of a child's final result receipt."""
    raw = json_bytes(state); require(len(raw) <= 2*1024**2, 'checkpoint_limit')
    temporary = work/'stage.json.tmp'
    with temporary.open('wb') as stream: stream.write(raw)
    os.replace(temporary, work/'stage.json')


def pinned_json(path, pin):
    value = json.loads(target.snapshot(path, pin, 2*1024**2))
    require(isinstance(value, dict), 'json_object_required')
    return value


def implementation():
    return {name: digest(ROOT/name) for name in IMPL}


def validate_preflight(report):
    require(report.get('case') == CASE and report.get('status') ==
            'EXPERT_TARGET_REFERENCE_TECHNICAL_PREPARATION_PASSED', 'preflight_case_or_status')
    require([report.get(k) for k in ('planned_cases', 'attempted_cases', 'succeeded_cases',
            'failed_cases', 'not_run_cases')] == [1, 1, 1, 0, 0], 'preflight_denominators')
    require(all(report.get(k) == 'PASS' for k in ('source_snapshot', 'source_grid',
            'reference_generation', 'reference_save', 'preparation')), 'preflight_input_gates')
    require(all(report.get(k) is False for k in ('usable_for_training', 'real_fit_allowed',
            'lesion_type_admission', 'pathology_confirmed_for_region', 'encoder_constructed', 'head_constructed'))
            and all(report.get(k) == 0 for k in ('weight_loads', 'forward_intents', 'encoder_forwards', 'fit_runs'))
            and report.get('type_status') == 'unknown', 'preflight_scope')
    r = report['resources']
    require(r.get('status') == 'COMPLETED' and r.get('cleanup_confirmed') is True
            and r.get('sample_count', 0) > 0 and report.get('temporary_files_removed') is True,
            'preflight_resource_or_cleanup')
    require(report['reader_worker_limits_requested'] and max(report['reader_worker_limits_requested']) <= 4,
            'preflight_reader_budget')
    witness = report['source_witness']
    require(witness.get('patient_id') == CASE and witness.get('split') == 'train'
            and witness.get('source_dataset') == 'TCIA_Vestibular_Schwannoma_SEG', 'fixed_patient_split')
    require(report['label_qualification'].get('tier') == target.TIER
            and report['label_qualification'].get('status') == 'DEVELOPMENT_LABEL_COMPONENT_QUALIFIED', 'clinical_label_required')
    prepared = report['prepared']; recovery = prepared['recovery']; coverage = prepared['support_coverage']
    require(recovery['recovered_tokens'] == 254 and recovery['default_tokens'] == 250
            and recovery['all_candidate_footprints_covered'] is True
            and recovery['default_patch_values_bit_identical'] is True
            and coverage['support_patch_count'] == coverage['independent_oracle_aabb_patch_count'] == 7
            and coverage['oracle_support_complete'] is True and coverage['raw_support_clipped'] is False
            and len(prepared['reference_token_indices']) == len(prepared['control_token_indices']) == 7,
            'reviewed_support_incomplete')
    pins = report.get('implementation_sha256', {})
    require(bool(pins) and all(name in IMPL or name == 'tests/test_p5_expert_target_input.py' for name in pins),
            'preflight_implementation_scope')
    require(all(digest(ROOT/name) == pin for name, pin in pins.items()), 'preflight_implementation_changed')


def load_context(paths, pins):
    """External SHA expectations precede decoding; no checkpoint or MR read here."""
    require(set(paths) == set(pins) == set(PINS), 'context_fields')
    report = pinned_json(paths['preflight'], pins['preflight']); validate_preflight(report)
    registry = pinned_json(paths['registry'], pins['registry'])
    require(registry.get('schema') == target.LABEL_SCHEMA and registry.get('scope') ==
            'DEVELOPER_LABEL_COMPONENT_NOT_TRAINING_OR_PRODUCT_APPROVAL', 'registry_scope')
    require(report['registry_sha256'] == pins['registry'] and report['inputs_sha256'] == pins['inputs'], 'preflight_external_pins')
    label = target.qualify_label(registry['entries'][CASE], report['source_witness'])
    require(label == report['label_qualification'], 'reviewed_label_changed')
    artifact = report['reference_artifact']; bindings = artifact['bindings']
    require(artifact['file_sha256'] == pins['reference'] and artifact['safe_roundtrip'] is True
            and artifact['persisted_and_reread'] is True and bindings['patient_id'] == CASE
            and bindings['registry_sha256'] == pins['registry'] and bindings['label_tier'] == target.TIER
            and bindings['source_witness_sha256'] == target.jd(report['source_witness']), 'reference_binding')
    mask, meta = target.load_reference(paths['reference'], pins['reference'], bindings)
    require(meta['mask_sha256'] == artifact['mask_sha256'], 'reference_mask_changed')
    manifest, index = target.source_inputs(paths['inputs'], pins['inputs'])
    rows = [r for r in manifest['records'] if r['patient_id'] == CASE]
    require(len(rows) == 1 and rows[0]['split'] == 'train' and rows[0]['source_dataset'] ==
            report['source_witness']['source_dataset'], 'input_case_or_split')
    return {'paths': {k: str(Path(v).resolve()) for k, v in paths.items()}, 'pins': dict(pins),
            'report': report, 'registry': registry, 'mask': mask, 'reference_meta': meta,
            'record': rows[0], 'index': index}


def execution_spec(context, run_output):
    from neurovfm_static_audit import _verify_source_manifest
    config_path = ENCODER.parent/'config.json'
    # Small config/source metadata only. The checkpoint is explicitly not read.
    pinned_json(config_path, head.NORMALIZATION_SHA)
    source = _verify_source_manifest(SOURCE)
    require(target.jd(source) == head.SOURCE_SHA, 'official_source_contract')
    return {'schema': 'MUI_VS004_FROZEN_FEATURE_EXECUTION_REQUEST_V1', 'case': CASE,
            'status': 'READY_FOR_AUTHORIZATION_REQUEST', 'authorized': False,
            'paths': context['paths'], 'pins': context['pins'], 'resources': dict(RESOURCE),
            'model_contract': head.contract(), 'implementation_sha256': implementation(),
            'encoder_path': str(ENCODER.resolve()), 'normalization_path': str(config_path.resolve()),
            'official_source_path': str(SOURCE.resolve()), 'position_wheel_path': str(WHEEL.resolve()),
            'position_wheel_sha256': '714135704d54f42adc77585d54747e9d42580e03746ca90441e869ba7b3fc324',
            'cwd': str(ROOT), 'environment': {'PYTHONDONTWRITEBYTECODE': '1', 'OMP_NUM_THREADS': '4',
                'OPENBLAS_NUM_THREADS': '4', 'MKL_NUM_THREADS': '4', 'VECLIB_MAXIMUM_THREADS': '4',
                'NUMEXPR_NUM_THREADS': '4', 'ITK_GLOBAL_DEFAULT_NUMBER_OF_THREADS': '4'},
            'weights_verification': 'EXPECTED_SHA_DECLARED_NOT_READ_BY_REQUEST_BUILDER',
            'run_output': str(Path(run_output).resolve()), 'expected_tokens': 254,
            'expected_reference_tokens': 7, 'expected_control_tokens': 7,
            'label_tier': target.TIER, 'source_label': 'schwannoma', 'source_label_is_prediction': False,
            'required_authorization': 'ONE_FIXED_VS004_CPU_ENCODER_NO_HEAD_NO_FIT_NO_RETRY',
            'cpu_gpu_operator_equivalence': 'UNPROVEN', 'type_status': 'unknown',
            'real_trainable_features': 0, 'fit_runs': 0, 'lesion_type_admission': False}


def build_request(context, output, run_output):
    require(not Path(output).parent.exists() and not Path(run_output).parent.exists(), 'output_directory_exists')
    request = execution_spec(context, run_output)
    Path(output).parent.mkdir()
    pin = write_json(output, request)
    argv = ['/opt/miniconda3/envs/boa/bin/python', str(Path(__file__).resolve()), '--execute-single-encoder',
            '--request', str(Path(output).resolve()), '--request-sha256', pin, '--case', CASE]
    validation = {'status': 'REQUEST_BUILT_NOT_AUTHORIZED_NOT_RUN', 'request_sha256': pin,
                  'actual_future_argv': argv, 'encoder_constructed': False, 'weight_loads': 0,
                  'cwd': str(ROOT), 'environment': request.get('environment', {}),
                  'encoder_forwards': 0, 'fit_runs': 0, 'mr_pixel_reads': 0,
                  'new_preprocessing_runs': 0, 'reference_generated': False}
    write_json(Path(output).parent/'validation.json', validation)
    return validation


def observe_preparation(series, mask, mr_dir):
    """Observe the identical reviewed pure-input path without editing its source."""
    import neurovfm_lesion_feature_probe as probe
    import neurovfm_real_input_technical_probe as runtime
    capture = {}; loader = runtime._load_official_preprocessor
    recover = probe.recover_token_selection; coverage = probe.voxel_support_coverage
    def observed_loader(*args, **kwargs):
        cls, normalization = loader(*args, **kwargs)
        class Observed(cls):
            def load_study(self, *args, **kwargs):
                batch = super().load_study(*args, **kwargs)
                capture.update(batch=batch, normalization_class=normalization)
                return batch
        return Observed, normalization
    def observed_selection(full, coords, *args, **kwargs):
        chosen, receipt = recover(full, coords, *args, **kwargs)
        capture.update(patches=full[chosen].copy(), coordinates=coords[chosen].astype(np.int64))
        return chosen, receipt
    def observed_coverage(mask, source_affine, processed_affine, *args, **kwargs):
        capture.update(source_affine=np.array(source_affine, copy=True), processed_affine=np.array(processed_affine, copy=True))
        return coverage(mask, source_affine, processed_affine, *args, **kwargs)
    with patch.object(runtime, '_load_official_preprocessor', side_effect=observed_loader), \
         patch.object(probe, 'recover_token_selection', side_effect=observed_selection), \
         patch.object(probe, 'voxel_support_coverage', side_effect=observed_coverage):
        capture['prepared'] = target.prepare_tokens(series, mask, mr_dir)
    import torch
    batch = capture['batch']; count = len(capture['patches'])
    batch.update(img=torch.from_numpy(capture['patches']).float(), coords=torch.from_numpy(capture['coordinates']).long(),
                 series_cu_seqlens=torch.tensor([0, count], dtype=torch.int32),
                 study_cu_seqlens=torch.tensor([0, count], dtype=torch.int32), series_max_len=count)
    return capture


def prepare_fixed(context, work, state):
    from neurovfm_lesion_feature_probe import read_source_limited

    from vs_seg_t1_adapter import _identity_mr_rescale_digest
    state['stage'] = 'SOURCE_SNAPSHOT'
    state['source_snapshot'] = 'RUNNING'; checkpoint(work, state)
    witness, _, _, images = target.header_witness(context['record'], context['index'])
    require(witness == context['report']['source_witness'], 'source_witness_changed')
    folder = work/'mr'; folder.mkdir()
    for i, raw in enumerate(images.values()):
        path = folder/f'{i:04}.dcm'
        with path.open('xb') as stream: stream.write(raw)
        path.chmod(0o600)
    state.update(source_snapshot='PASS', stage='SOURCE_GRID')
    state['source_grid'] = 'RUNNING'; checkpoint(work, state)
    counts = []; volumes = read_source_limited(str(folder), counts).series
    require(len(volumes) == 1 and counts and max(counts) <= 4, 'source_or_reader_budget')
    series = volumes[0]; bound = context['reference_meta']['bindings']
    require(series.affine is not None and target.jd(series.source_binding) == bound['source_binding_sha256']
            and target.jd(series.geometry_binding) == bound['geometry_binding_sha256']
            and list(series.volume.shape) == bound['shape_zyx'], 'actual_source_reference_grid_changed')
    require(_identity_mr_rescale_digest(series) == context['report']['rescale_identity_sha256'], 'source_rescale_changed')
    state.update(source_grid='PASS', reader_worker_limits_requested=counts, stage='OFFICIAL_PREPARATION')
    checkpoint(work, state)
    return observe_preparation(series, context['mask'], str(folder))


def validate_prepared(capture, context):
    p = capture['prepared']; expected = context['report']['prepared']
    require(p == expected, 'reviewed_prepared_input_changed')
    tokens, coords, batch = capture['patches'], capture['coordinates'], capture['batch']
    require(tokens.dtype == np.float32 and tokens.shape == (254, 1024) and np.isfinite(tokens).all()
            and coords.dtype == np.int64 and coords.shape == (254, 3), 'prepared_array_shape_or_values')
    require(array_digest(tokens) == p['selected_patch_values_sha256']
            and array_digest(coords) == p['token_coordinates_sha256'], 'prepared_array_digest')
    require(np.array_equal(np.asarray(batch['img']), tokens) and np.array_equal(np.asarray(batch['coords']), coords)
            and np.asarray(batch['series_cu_seqlens']).tolist() == [0, 254]
            and np.asarray(batch['study_cu_seqlens']).tolist() == [0, 254]
            and batch['series_max_len'] == 254 and batch['mode'] == ['mri']
            and len(batch['path']) == len(batch['size']) == 1, 'packed_batch_inconsistent')
    require(all(np.asarray(capture[k]).shape == (4, 4) and np.isfinite(capture[k]).all()
            for k in ('source_affine', 'processed_affine')), 'actual_affine_invalid')
    require(np.allclose(np.linalg.solve(capture['processed_affine'], capture['source_affine']),
            p['support_coverage']['centre_mapping']['source_to_processed_index_matrix'], rtol=0, atol=1e-10),
            'actual_processed_geometry_changed')


def encode_real(capture, work, state):
    import torch
    from neurovfm_cpu_encoder_probe import _build_cpu_class
    state['stage'] = 'MODEL_PINS'
    checkpoint(work, state)
    config = pinned_json(ENCODER.parent/'config.json', head.NORMALIZATION_SHA)
    require(digest(ENCODER) == head.ENCODER_SHA, 'encoder_weights_sha')
    require(digest(WHEEL) == '714135704d54f42adc77585d54747e9d42580e03746ca90441e869ba7b3fc324', 'position_wheel_sha')
    batch = capture['batch']
    normalize = capture['normalization_class'](custom_stats_list=config.get('normalization_stats'))
    normalized = normalize.normalize(batch['img'].clone(), batch['mode'], batch['path'],
        cu_seqlens=batch['series_cu_seqlens'], sizes=batch['size'])
    require(normalized.shape == (254, 1024) and torch.isfinite(normalized).all(), 'normalized_tokens_invalid')
    state.update(stage='ENCODER_CONSTRUCTION', normalization='PASS')
    checkpoint(work, state)
    encoder = _build_cpu_class(SOURCE, WHEEL)(**config['params']).eval()
    state.update(encoder_constructed=True, stage='WEIGHT_LOAD', weight_loads=1)
    checkpoint(work, state)
    # Rehash and load through the same FD, preventing a replacement-path race.
    with ENCODER.open('rb') as stream:
        import hashlib
        h = hashlib.sha256()
        for block in iter(lambda: stream.read(1024**2), b''): h.update(block)
        require(h.hexdigest() == head.ENCODER_SHA, 'encoder_open_file_sha')
        stream.seek(0)
        encoder.load_state_dict(torch.load(stream, map_location='cpu', weights_only=True), strict=True)
    state['stage'] = 'ENCODER_FORWARD'
    write_json(work/'forward-intent.json', {'case': CASE, 'attempt': 1,
        'request_sha256': state.get('request_sha256'), 'origin': state.get('origin')})
    state['forward_intents'] = state['encoder_attempts'] = 1
    checkpoint(work, state)
    with torch.inference_mode(), torch.autocast('cpu', dtype=torch.bfloat16):
        features = encoder(normalized, batch['coords'], cu_seqlens=batch['series_cu_seqlens'],
                           max_seqlen=batch['series_max_len'], use_flash_attn=False)
    state['encoder_forwards'] = 1
    checkpoint(work, state)
    return features.float().numpy()


def feature_bindings(context, capture):
    meta = context['reference_meta']; bound = meta['bindings']
    return dict(bound, mask_sha256=meta['mask_sha256'], reference_file_sha256=context['pins']['reference'],
        preflight_sha256=context['pins']['preflight'], inputs_sha256=context['pins']['inputs'],
        source_geometry_sha256=array_digest(capture['source_affine']),
        processed_geometry_sha256=array_digest(capture['processed_affine']),
        token_coordinates_sha256=capture['prepared']['token_coordinates_sha256'],
        selected_patch_values_sha256=capture['prepared']['selected_patch_values_sha256'])


def validate_arrays(arrays, bindings):
    require(set(arrays) == ARRAY_NAMES, 'feature_members')
    f, c, a, b = (arrays[k] for k in ('features', 'coordinates', 'lesion_indices', 'control_indices'))
    require(f.dtype == np.float32 and f.shape == (254, 768) and np.isfinite(f).all(), 'feature_values')
    require(c.dtype == np.int64 and c.shape == (254, 3) and (c >= 0).all()
            and len(set(map(tuple, c))) == 254 and array_digest(c) == bindings['token_coordinates_sha256'], 'feature_coordinates')
    require(all(v.dtype == np.int64 and v.shape == (7,) and (v >= 0).all() and (v < 254).all()
                and len(set(v.tolist())) == 7 for v in (a, b)) and not set(a) & set(b), 'feature_indices')


def write_arrays(path, arrays, meta):
    validate_arrays(arrays, meta['bindings'])
    value = dict(meta, arrays_sha256={k: array_digest(v) for k, v in arrays.items()})
    payload = io.BytesIO()
    np.savez_compressed(payload, **arrays, metadata_json=np.frombuffer(json_bytes(value), dtype=np.uint8))
    raw = payload.getvalue(); require(len(raw) <= LIMIT, 'feature_file_limit')
    with Path(path).open('xb') as stream: stream.write(raw)
    return target.sha(raw), value


def read_arrays(path, pin, bindings):
    raw = target.snapshot(path, pin, LIMIT)
    return read_array_snapshot(raw, pin, bindings)


def read_array_snapshot(raw, pin, bindings):
    require(0 < len(raw) <= LIMIT and target.sha(raw) == pin, 'feature_snapshot_sha_or_limit')
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        infos = archive.infolist()
        require(len(infos) == 5 and {v.filename for v in infos} == {n+'.npy' for n in ARRAY_NAMES | {'metadata_json'}}
                and sum(v.file_size for v in infos) <= LIMIT and all(not v.flag_bits & 1 for v in infos), 'feature_zip_members')
        shapes = {'features': ((254, 768), np.dtype('float32')), 'coordinates': ((254, 3), np.dtype('int64')),
                  'lesion_indices': ((7,), np.dtype('int64')), 'control_indices': ((7,), np.dtype('int64'))}
        for entry in infos:
            key = entry.filename[:-4]
            with archive.open(entry) as stream:
                version = np.lib.format.read_magic(stream)
                require(version in ((1, 0), (2, 0)), 'feature_npy_version')
                read = np.lib.format.read_array_header_1_0 if version == (1, 0) else np.lib.format.read_array_header_2_0
                shape, fortran, dtype = read(stream, max_header_size=8192)
                require(not fortran and ((len(shape) == 1 and 0 < shape[0] <= 65536 and dtype == np.uint8)
                    if key == 'metadata_json' else (shape, dtype) == shapes[key]), 'feature_npy_shape_or_dtype')
                require(stream.tell()+int(np.prod(shape))*dtype.itemsize == entry.file_size, 'feature_npy_payload')
    with np.load(io.BytesIO(raw), allow_pickle=False) as stored:
        meta = json.loads(stored['metadata_json'].tobytes())
        arrays = {k: stored[k].copy() for k in ARRAY_NAMES}
    require(meta.get('bindings') == bindings and meta.get('contract') == head.contract(), 'feature_identity_or_representation')
    require(meta.get('arrays_sha256') == {k: array_digest(v) for k, v in arrays.items()}, 'feature_array_digest')
    validate_arrays(arrays, bindings)
    return arrays, meta


def run_pipeline(context, work, state, *, prepare=prepare_fixed, encode=encode_real, origin=REAL):
    require(origin in (REAL, SIM), 'execution_origin')
    state.update(origin=origin, stage='INPUT_PREPARATION', preparation='RUNNING')
    checkpoint(work, state)
    capture = prepare(context, work, state); validate_prepared(capture, context)
    state.update(preparation='PASS', stage='ENCODER_EXECUTION', encoder='RUNNING')
    checkpoint(work, state)
    features = encode(capture, work, state)
    arrays = {'features': features, 'coordinates': capture['coordinates'],
        'lesion_indices': np.array(capture['prepared']['reference_token_indices'], dtype=np.int64),
        'control_indices': np.array(capture['prepared']['control_token_indices'], dtype=np.int64)}
    bindings = feature_bindings(context, capture); validate_arrays(arrays, bindings)
    state.update(encoder='PASS', stage='DRAFT_SAVE', feature_save='RUNNING')
    checkpoint(work, state)
    pin, meta = write_arrays(work/'draft-features.npz', arrays,
        {'schema': 'MUI_EXPERT_FEATURE_DRAFT_V1', 'origin': origin, 'contract': head.contract(), 'bindings': bindings})
    restored, _ = read_arrays(work/'draft-features.npz', pin, bindings)
    require(all(np.array_equal(restored[k], v) for k, v in arrays.items()), 'feature_roundtrip_changed')
    state.update(feature_save='PASS', stage='COMPLETE', status='ENCODED_PENDING_MONITORED_PUBLICATION',
                 draft_file_sha256=pin, bindings=bindings, arrays_sha256=meta['arrays_sha256'])
    checkpoint(work, state)


def initial_state():
    return {'case': CASE, 'status': 'STOPPED_FEATURE_EXECUTION', 'stage': 'WAIT_MONITOR',
        'source_snapshot': 'NOT_RUN', 'source_grid': 'NOT_RUN', 'preparation': 'NOT_RUN',
        'encoder': 'NOT_RUN', 'feature_save': 'NOT_RUN', 'encoder_constructed': False,
        'weight_loads': 0, 'forward_intents': 0, 'encoder_attempts': 0, 'encoder_forwards': 0,
        'head_constructed': False, 'fit_runs': 0, 'type_status': 'unknown'}


def stopped(state, exc):
    state.setdefault('failure_stage', state['stage'])
    state.update(status='STOP_CANCELLED' if isinstance(exc, KeyboardInterrupt) else 'STOPPED_FEATURE_EXECUTION', error_type=type(exc).__name__,
                 failure_code=str(exc) if isinstance(exc, FeatureRejected) else 'feature_execution_exception')
    for name in ('source_snapshot', 'source_grid', 'preparation', 'encoder', 'feature_save'):
        if state[name] == 'RUNNING': state[name] = 'FAILED'


def read_request(path, pin):
    request = pinned_json(path, pin)
    require(request.get('pins') == PINS and request.get('case') == CASE, 'fixed_request_pins')
    context = load_context(request['paths'], request['pins'])
    require(request == execution_spec(context, request['run_output']), 'request_contract_or_implementation_changed')
    return request, context


def child(request_path, request_pin, work):
    state = initial_state()
    state['request_sha256'] = request_pin
    try:
        deadline = time.monotonic()+900
        while not (work/'permit').exists():
            require(time.monotonic() < deadline, 'monitor_permit_missing'); time.sleep(.02)
        import torch
        torch.set_num_threads(4); torch.set_num_interop_threads(1)
        _, context = read_request(request_path, request_pin)
        run_pipeline(context, work, state)
    except Exception as exc:
        stopped(state, exc)
    write_json(work/'result.json', state)


def publication(work, output_dir, state, resources, context, request_pin, *, draft_snapshot=None):
    require(draft_snapshot is not None and state.get('temporary_files_removed') is True
            and not work.exists(), 'temporary_cleanup_not_confirmed')
    require(resources.get('status') == 'COMPLETED' and resources.get('cleanup_confirmed') is True
            and resources.get('sample_count', 0) > 0 and resources['peak_group_rss_bytes'] < RESOURCE['rss_stop_bytes'],
            'execution_monitor_not_passed')
    require(state.get('status') == 'ENCODED_PENDING_MONITORED_PUBLICATION'
            and state.get('encoder_attempts') == state.get('encoder_forwards') == state.get('forward_intents') == 1
            and state.get('encoder') == state.get('feature_save') == state.get('preparation') == 'PASS'
            and state.get('fit_runs') == 0 and state.get('head_constructed') is False, 'execution_receipt_incomplete')
    arrays, meta = read_array_snapshot(draft_snapshot, state['draft_file_sha256'], state['bindings'])
    expected = dict(context['reference_meta']['bindings'], mask_sha256=context['reference_meta']['mask_sha256'],
        reference_file_sha256=context['pins']['reference'], preflight_sha256=context['pins']['preflight'],
        inputs_sha256=context['pins']['inputs'])
    require(all(state['bindings'].get(k) == v for k, v in expected.items()), 'publication_source_changed')
    require(meta.get('origin') == state['origin'] and state['origin'] in (REAL, SIM), 'draft_origin')
    require(np.array_equal(arrays['lesion_indices'], context['report']['prepared']['reference_token_indices'])
            and np.array_equal(arrays['control_indices'], context['report']['prepared']['control_token_indices']), 'published_indices_changed')
    receipt = {'schema': 'MUI_EXPERT_FEATURE_EXECUTION_RECEIPT_V1', 'case': CASE,
        'origin': state['origin'], 'status': 'MONITORED_ENCODING_COMPLETED', 'request_sha256': request_pin,
        'bindings': state['bindings'], 'contract': head.contract(), 'resources': resources,
        'arrays_sha256': meta['arrays_sha256'], 'encoder_attempts': 1, 'encoder_forwards': 1,
        'head_constructed': False, 'fit_runs': 0, 'implementation_sha256': implementation(),
        'temporary_files_removed': True,
        'reference_indices': arrays['lesion_indices'].tolist(), 'control_indices': arrays['control_indices'].tolist()}
    receipt_path = output_dir/'execution-receipt.json'; receipt_pin = target.sha(json_bytes(receipt))
    final_meta = {'schema': 'MUI_EXPERT_FROZEN_FEATURES_V1', 'origin': state['origin'],
        'contract': head.contract(), 'bindings': state['bindings'], 'execution_receipt_sha256': receipt_pin,
        'source_dataset': context['record']['source_dataset'], 'split': 'train', 'source_label': 'schwannoma',
        'source_label_tier': target.TIER, 'source_label_is_prediction': False, 'type_status': 'unknown',
        'pathology_confirmed_for_region': False, 'real_fit_allowed': False, 'usable_for_training': False,
        'lesion_type_admission': False, 'classification_head_trained': False,
        'control_is_clinically_normal': 'UNVERIFIED', 'cpu_gpu_operator_equivalence': 'UNPROVEN'}
    feature_path = output_dir/'expert-features.npz'; pending = output_dir/'.expert-features.pending.npz'
    pin, final_meta = write_arrays(pending, arrays, final_meta)
    reopened, reopened_meta = read_arrays(pending, pin, state['bindings'])
    require(reopened_meta == final_meta and all(np.array_equal(reopened[k], v) for k, v in arrays.items()),
            'publication_staging_roundtrip_changed')
    write_json(receipt_path, receipt)
    os.link(pending, feature_path)  # exclusive; never replaces a previous artifact
    pending.unlink()
    loaded, _ = load_features(feature_path, pin, receipt_path, receipt_pin, state['bindings'], expected_origin=state['origin'])
    require(all(np.array_equal(loaded[k], v) for k, v in arrays.items()), 'published_roundtrip_changed')
    return {'feature_file_sha256': pin, 'execution_receipt_sha256': receipt_pin,
            'safe_roundtrip_bit_identical': True, 'published_origin': state['origin']}


def load_features(path, pin, receipt_path, receipt_pin, bindings, *, expected_origin=REAL):
    receipt = pinned_json(receipt_path, receipt_pin)
    require(receipt.get('schema') == 'MUI_EXPERT_FEATURE_EXECUTION_RECEIPT_V1'
            and receipt.get('origin') == expected_origin and expected_origin in (REAL, SIM)
            and receipt.get('case') == bindings['patient_id'] == CASE
            and receipt.get('status') == 'MONITORED_ENCODING_COMPLETED'
            and receipt.get('bindings') == bindings and receipt.get('contract') == head.contract(), 'execution_receipt_identity')
    require(receipt.get('encoder_attempts') == receipt.get('encoder_forwards') == 1
            and receipt.get('fit_runs') == 0 and receipt.get('head_constructed') is False
            and receipt['resources'].get('status') == 'COMPLETED'
            and receipt['resources'].get('cleanup_confirmed') is True
            and receipt.get('temporary_files_removed') is True, 'execution_receipt_scope')
    arrays, meta = read_arrays(path, pin, bindings)
    require(meta.get('schema') == 'MUI_EXPERT_FROZEN_FEATURES_V1' and meta.get('origin') == expected_origin
            and meta.get('execution_receipt_sha256') == receipt_pin
            and meta['arrays_sha256'] == receipt['arrays_sha256']
            and arrays['lesion_indices'].tolist() == receipt['reference_indices']
            and arrays['control_indices'].tolist() == receipt['control_indices'], 'feature_execution_binding')
    require(all(meta.get(k) is False for k in ('source_label_is_prediction', 'pathology_confirmed_for_region',
            'real_fit_allowed', 'usable_for_training', 'lesion_type_admission', 'classification_head_trained'))
            and meta.get('type_status') == 'unknown' and meta.get('source_label_tier') == target.TIER
            and meta.get('source_label') == 'schwannoma' and meta.get('split') == 'train', 'feature_unapproved_qualification')
    return arrays, meta


def bound_packet(arrays, meta):
    b = meta['bindings']
    identity = {'patient_id': b['patient_id'], 'lesion_id': 'EXPERT_TV', 'mask_version': b['reference_version'],
        'mask_sha256': b['mask_sha256'], 'source_binding_sha256': b['source_binding_sha256'],
        'source_geometry_sha256': b['source_geometry_sha256'], 'processed_geometry_sha256': b['processed_geometry_sha256'],
        'feature_sha256': array_digest(arrays['features']), 'lesion_token_indices_sha256': array_digest(arrays['lesion_indices'])}
    packet = {'schema': 'MUI_BOUND_LESION_TOKEN_PACKET_V1', 'contract': head.contract(), 'identity': identity,
        'features': arrays['features'], 'lesion_indices': arrays['lesion_indices'],
        'lesion_indices_sha256': identity['lesion_token_indices_sha256'], 'usable_for_training': False,
        'real_fit_allowed': False, 'origin': meta['origin'], 'data_role': 'EXPERT_TARGET_FEATURES_NOT_FIT_READY'}
    head.pool_bound_features(packet, identity)
    return packet


def parent(request_path, request_pin):
    request, context = read_request(request_path, request_pin)
    output = Path(request['run_output']); require(not output.parent.exists(), 'execution_output_exists')
    output.parent.mkdir()
    write_json(output.parent/'attempt-reservation.json', {'case': CASE, 'encoder_attempt_cap': 1, 'request_sha256': request_pin})
    work = Path(tempfile.mkdtemp(prefix='expert-features-', dir=output.parent))
    from remind_mr_input_preflight import supervise
    command = [sys.executable, str(Path(__file__).resolve()), '--execute-single-encoder', '--case', CASE,
               '--request', str(Path(request_path).resolve()), '--request-sha256', request_pin, '--child-work', str(work)]
    try:
        resources = supervise(command, work, timeout=900, rss_limit=12*1024**3)
    except (KeyboardInterrupt, Exception) as exc:
        # The old supervisor does try stop_group in its finally, but without an
        # outcome we cannot prove that cleanup or even process launch succeeded.
        resources = {'status': 'STOP_CANCELLED' if isinstance(exc, KeyboardInterrupt) else 'STOP_SUPERVISOR_EXCEPTION',
            'error_type': type(exc).__name__, 'child_launched': None, 'cleanup_confirmed': False,
            'cleanup_status': 'UNKNOWN_SUPERVISOR_DID_NOT_RETURN', 'sample_count': 0,
            'peak_group_rss_bytes': None, 'timeout_seconds': 900, 'rss_stop_bytes': 12*1024**3,
            'monitor': 'sampled_process_group_not_hard_limit'}
    launched = resources.get('child_launched')
    state = initial_state(); state.update(resources=resources, planned_cases=1,
        attempted_cases=int(launched) if isinstance(launched, bool) else None,
        not_run_cases=int(not launched) if isinstance(launched, bool) else None,
        forward_intent_exists=(work/'forward-intent.json').exists(), request_sha256=request_pin)
    if launched is None and not any((work/name).exists() for name in ('stage.json', 'result.json', 'forward-intent.json')):
        state.update(encoder_attempts=None, encoder_forwards=None, forward_intents=None,
                     encoder_constructed=None, weight_loads=None, forward_completion='UNKNOWN_SUPERVISOR_DID_NOT_RETURN')
    draft = None
    try:
        for name in ('stage.json', 'result.json'):
            if (work/name).is_file():
                with (work/name).open('rb') as stream: raw = stream.read(2*1024**2+1)
                require(len(raw) <= 2*1024**2, 'worker_receipt_limit')
                progress = json.loads(raw)
                require(progress.get('case') == CASE and progress.get('request_sha256') == request_pin, 'worker_receipt_identity')
                state.update(progress)
                state.update(attempted_cases=1, not_run_cases=0)
        if (work/'forward-intent.json').is_file():
            with (work/'forward-intent.json').open('rb') as stream: raw = stream.read(4097)
            require(len(raw) <= 4096, 'intent_receipt_limit'); intent = json.loads(raw)
            require(intent.get('case') == CASE and intent.get('attempt') == 1
                    and intent.get('request_sha256') == request_pin, 'intent_receipt_identity')
            state['forward_intents'] = state['encoder_attempts'] = 1
            state.update(attempted_cases=1, not_run_cases=0)
            if state['encoder_forwards'] == 0:
                state['stage'] = 'ENCODER_FORWARD'
                state['forward_completion'] = 'UNKNOWN_NO_FINAL_RECEIPT'
        if resources['status'] != 'COMPLETED':
            state.update(status=resources['status'], failure_stage=state.get('failure_stage', state['stage']))
            for name in ('source_snapshot', 'source_grid', 'preparation', 'encoder', 'feature_save'):
                if state.get(name) == 'RUNNING': state[name] = 'INTERRUPTED'
        elif state.get('status') == 'ENCODED_PENDING_MONITORED_PUBLICATION':
            draft = target.snapshot(work/'draft-features.npz', state['draft_file_sha256'], LIMIT)
            read_array_snapshot(draft, state['draft_file_sha256'], state['bindings'])
    except (KeyboardInterrupt, Exception) as exc:
        stopped(state, exc)
    finally:
        try:
            if (work/'child.log').is_file(): shutil.copyfile(work/'child.log', output.parent/'child.log')
        except (KeyboardInterrupt, OSError) as exc:
            state.update(status='STOP_LOG_PERSISTENCE', failure_stage='LOG_PERSISTENCE', error_type=type(exc).__name__)
        if resources.get('cleanup_confirmed') is True:
            try: shutil.rmtree(work); state['temporary_files_removed'] = True
            except (KeyboardInterrupt, OSError):
                state.update(status='STOP_CLEANUP', temporary_files_removed=False, failure_stage='TEMPORARY_CLEANUP')
        else:
            state.update(temporary_files_removed=False)
            if resources['status'] not in ('STOP_CANCELLED', 'STOP_SUPERVISOR_EXCEPTION'):
                state.update(status='STOP_CLEANUP', failure_stage='PROCESS_GROUP_CLEANUP')
    # No completed receipt or loadable final feature is issued before *both*
    # process-group and temporary-file cleanup have succeeded.
    if (draft is not None and state.get('temporary_files_removed') is True and resources['status'] == 'COMPLETED'
            and state['status'] == 'ENCODED_PENDING_MONITORED_PUBLICATION'):
        try:
            state['stage'] = 'PUBLICATION'
            state.update(publication(work, output.parent, state, resources, context, request_pin, draft_snapshot=draft))
            state['status'] = 'FROZEN_EXPERT_FEATURES_PUBLISHED_NOT_CLASSIFICATION'
        except (KeyboardInterrupt, Exception) as exc:
            stopped(state, exc)
    state['succeeded_cases'] = int(state['status'] == 'FROZEN_EXPERT_FEATURES_PUBLISHED_NOT_CLASSIFICATION')
    state['failed_cases'] = (None if state['attempted_cases'] is None
        else state['attempted_cases']-state['succeeded_cases'])
    state['unknown_attempted_cases'] = int(state['attempted_cases'] is None)
    state.update(real_fit_allowed=False, usable_for_training=False, lesion_type_admission=False,
                 pathology_confirmed_for_region=False, fit_runs=0, type_status='unknown')
    write_json(output, state)
    return 0 if state['succeeded_cases'] else 1


def main():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--build-execution-request', action='store_true')
    mode.add_argument('--execute-single-encoder', action='store_true')
    p.add_argument('--case', required=True, choices=[CASE]); p.add_argument('--output', type=Path)
    p.add_argument('--run-output', type=Path); p.add_argument('--request', type=Path); p.add_argument('--request-sha256')
    for name in PINS:
        p.add_argument('--'+name, type=Path); p.add_argument('--'+name+'-sha256')
    p.add_argument('--child-work', type=Path, help=argparse.SUPPRESS)
    args = p.parse_args()
    if args.build_execution_request:
        paths = {k: getattr(args, k) for k in PINS}; pins = {k: getattr(args, k+'_sha256') for k in PINS}
        require(pins == PINS and all(paths.values()) and args.output and args.run_output and not args.child_work, 'fixed_build_arguments')
        value = build_request(load_context(paths, pins), args.output, args.run_output)
        print(json.dumps(value)); return 0
    require(args.request is not None and args.request_sha256 is not None and args.output is None
            and all(getattr(args, k) is None for k in PINS), 'explicit_execution_request_required')
    for key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS',
                'NUMEXPR_NUM_THREADS', 'ITK_GLOBAL_DEFAULT_NUMBER_OF_THREADS'): os.environ[key] = '4'
    if args.child_work:
        return child(args.request, args.request_sha256, args.child_work)
    return parent(args.request, args.request_sha256)


if __name__ == '__main__':
    raise SystemExit(main())
