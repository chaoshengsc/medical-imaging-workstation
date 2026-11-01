"""Explicit protocol simulations; no actual MR decode/encoder/checkpoint/fit."""
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import zipfile
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import numpy as np
from test_p5_expert_target_input import label, source_fixture

from experiments import p5_expert_target_features as feature


def fixture():
    _, _, witness, _ = source_fixture()
    bindings = {'patient_id': feature.CASE, 'source_binding_sha256': 'a'*64,
        'geometry_binding_sha256': 'b'*64, 'source_witness_sha256': feature.target.jd(witness),
        'reference_version': 'c'*64, 'registry_sha256': 'd'*64, 'shape_zyx': [2, 2, 2],
        'label_tier': feature.target.TIER}
    coords = np.c_[np.arange(254), np.zeros(254), np.ones(254)].astype(np.int64)
    patches = np.arange(254*1024, dtype=np.float32).reshape(254, 1024)/1000
    prepared = {'recovery': {'recovered_tokens': 254, 'default_tokens': 250,
        'all_candidate_footprints_covered': True, 'default_patch_values_bit_identical': True},
        'support_coverage': {'support_patch_count': 7, 'independent_oracle_aabb_patch_count': 7,
        'oracle_support_complete': True, 'raw_support_clipped': False,
        'centre_mapping': {'source_to_processed_index_matrix': np.eye(4).tolist()}},
        'reference_token_indices': list(range(7)), 'control_token_indices': list(range(7, 14)),
        'token_coordinates_sha256': feature.array_digest(coords),
        'selected_patch_values_sha256': feature.array_digest(patches)}
    report = {'case': feature.CASE, 'status': 'EXPERT_TARGET_REFERENCE_TECHNICAL_PREPARATION_PASSED',
        'planned_cases': 1, 'attempted_cases': 1, 'succeeded_cases': 1, 'failed_cases': 0, 'not_run_cases': 0,
        'source_witness': witness, 'prepared': prepared, 'resources': resources(),
        'reader_worker_limits_requested': [4], 'temporary_files_removed': True,
        'label_qualification': feature.target.qualify_label(label(witness), witness),
        'registry_sha256': 'd'*64, 'inputs_sha256': feature.target.INPUT_SHA,
        'type_status': 'unknown', 'implementation_sha256': {'experiments/p5_expert_target_input.py':
            feature.digest(feature.ROOT/'experiments/p5_expert_target_input.py')}}
    report.update({k: 'PASS' for k in ('source_snapshot', 'source_grid', 'reference_generation', 'reference_save', 'preparation')})
    report.update({k: False for k in ('usable_for_training', 'real_fit_allowed', 'lesion_type_admission',
        'pathology_confirmed_for_region', 'encoder_constructed', 'head_constructed')})
    report.update({k: 0 for k in ('weight_loads', 'forward_intents', 'encoder_forwards', 'fit_runs')})
    context = {'report': report, 'reference_meta': {'bindings': bindings, 'mask_sha256': 'e'*64},
        'record': {'patient_id': feature.CASE, 'source_dataset': witness['source_dataset'], 'split': 'train'},
        'pins': {'reference': 'f'*64, 'preflight': '1'*64, 'inputs': feature.target.INPUT_SHA, 'registry': 'd'*64},
        'paths': {}, 'mask': np.ones((2, 2, 2), dtype=np.uint8), 'registry': {}, 'index': {}}
    capture = {'prepared': prepared, 'patches': patches, 'coordinates': coords,
        'source_affine': np.eye(4), 'processed_affine': np.eye(4),
        'batch': {'img': patches.copy(), 'coords': coords.copy(), 'series_cu_seqlens': np.array([0, 254], np.int32),
            'study_cu_seqlens': np.array([0, 254], np.int32), 'series_max_len': 254,
            'mode': ['mri'], 'path': ['fixture-only'], 'size': [[208, 208, 44]]}}
    return context, capture


def resources():
    return {'status': 'COMPLETED', 'cleanup_confirmed': True, 'sample_count': 3,
        'peak_group_rss_bytes': 123456, 'child_launched': True, 'timeout_seconds': 900,
        'rss_stop_bytes': 12*1024**3, 'monitor': 'sampled_process_group_not_hard_limit'}


def mock_encoder(capture, work, state):
    feature.write_json(work/'forward-intent.json', {'origin': feature.SIM, 'case': feature.CASE,
        'request_sha256': state.get('request_sha256'), 'attempt': 1})
    state.update(encoder_constructed=True, weight_loads=0, forward_intents=1, encoder_attempts=1, encoder_forwards=1)
    return np.arange(254*768, dtype=np.float32).reshape(254, 768)/10000


class Tensor:
    """Tiny explicit mock for batch plumbing; no torch/model numerical claim."""
    def __init__(self, value): self.value = np.asarray(value)
    def __array__(self, dtype=None): return np.asarray(self.value, dtype=dtype)
    def float(self): return Tensor(self.value.astype(np.float32))
    def long(self): return Tensor(self.value.astype(np.int64))
    def clone(self): return Tensor(self.value.copy())
    def numpy(self): return self.value
    @property
    def shape(self): return self.value.shape


def mock_torch():
    torch = types.ModuleType('torch')
    torch.from_numpy = Tensor; torch.tensor = lambda value, **kw: Tensor(np.array(value, dtype=kw.get('dtype')))
    torch.int32 = np.int32; torch.bfloat16 = 'MOCK_BFLOAT16'
    torch.isfinite = lambda value: np.isfinite(np.asarray(value))
    torch.inference_mode = lambda: nullcontext(); torch.autocast = lambda *a, **kw: nullcontext()
    torch.load = unittest.mock.Mock(return_value={'MOCK': True})
    return torch


class ExpertFeaturesTests(unittest.TestCase):
    def test_observation_packs_254_and_normalizer_encoder_receive_consistent_batch(self):
        import neurovfm_lesion_feature_probe as probe
        import neurovfm_real_input_technical_probe as runtime
        context, expected = fixture(); old = copy.deepcopy(expected['batch'])
        old.update(img=old['img'][:250], coords=old['coords'][:250], series_max_len=250,
                   series_cu_seqlens=np.array([0, 250]), study_cu_seqlens=np.array([0, 250]))
        class Preprocessor:
            def load_study(self, *args, **kwargs): return old
        def normalization(**kwargs):
            def normalize(values, mode, path, *, cu_seqlens, sizes):
                self.assertEqual(values.shape, (254, 1024)); self.assertEqual(np.asarray(cu_seqlens).tolist(), [0, 254])
                self.assertEqual(sizes, [[208, 208, 44]]); self.assertEqual(mode, ['mri'])
                self.assertEqual(path, ['fixture-only']); return values
            return types.SimpleNamespace(normalize=normalize)
        def prepared(*args):
            cls, _ = runtime._load_official_preprocessor(feature.SOURCE); cls().load_study(['fixture'])
            probe.recover_token_selection(expected['patches'], expected['coordinates'], None, None, None)
            probe.voxel_support_coverage(None, np.eye(4), np.eye(4))
            return expected['prepared']
        torch = mock_torch()
        with patch.dict(sys.modules, {'torch': torch}), \
             patch.object(runtime, '_load_official_preprocessor', return_value=(Preprocessor, normalization)), \
             patch.object(probe, 'recover_token_selection', return_value=(np.arange(254), {})), \
             patch.object(probe, 'voxel_support_coverage', return_value=(set(), {})), \
             patch.object(feature.target, 'prepare_tokens', side_effect=prepared):
            capture = feature.observe_preparation(None, None, 'fixture')
            feature.validate_prepared(capture, context)
            self.assertEqual(capture['batch']['series_max_len'], 254)
            self.assertEqual(np.asarray(capture['batch']['study_cu_seqlens']).tolist(), [0, 254])
            class Encoder:
                def eval(self): return self
                def load_state_dict(self, value, strict): self.loaded = value; self.strict = strict
                def __call__(self, values, coords, *, cu_seqlens, max_seqlen, use_flash_attn):
                    self_test.assertEqual(values.shape, (254, 1024)); self_test.assertEqual(coords.shape, (254, 3))
                    self_test.assertEqual(np.asarray(cu_seqlens).tolist(), [0, 254]); self_test.assertEqual(max_seqlen, 254)
                    self_test.assertFalse(use_flash_attn); return Tensor(np.ones((254, 768), np.float32))
            self_test = self
            with tempfile.TemporaryDirectory() as tmp:
                weight = Path(tmp)/'fixture.bin'; weight.write_bytes(b'EXPLICIT_MOCK_CHECKPOINT')
                pin = feature.digest(weight); state = feature.initial_state()
                def hash_mock(path): return pin if path == weight else '714135704d54f42adc77585d54747e9d42580e03746ca90441e869ba7b3fc324'
                with patch.object(feature, 'ENCODER', weight), patch.object(feature.head, 'ENCODER_SHA', pin), \
                     patch.object(feature, 'pinned_json', return_value={'params': {}}), \
                     patch.object(feature, 'digest', side_effect=hash_mock), \
                     patch('neurovfm_cpu_encoder_probe._build_cpu_class', return_value=Encoder) as build:
                    result = feature.encode_real(capture, Path(tmp), state)
                    self.assertEqual(result.shape, (254, 768)); build.assert_called_once(); torch.load.assert_called_once()
                    self.assertEqual(state['encoder_attempts'], 1); self.assertEqual(state['encoder_forwards'], 1)

    def test_protocol_execution_publication_roundtrip_and_existing_pool(self):
        context, capture = fixture(); state = feature.initial_state()
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)/'work'; work.mkdir(); out = Path(tmp)/'output'; out.mkdir()
            encoder = unittest.mock.Mock(side_effect=mock_encoder)
            feature.run_pipeline(context, work, state, prepare=lambda *a: capture, encode=encoder, origin=feature.SIM)
            encoder.assert_called_once()
            draft = feature.target.snapshot(work/'draft-features.npz', state['draft_file_sha256'], feature.LIMIT)
            shutil.rmtree(work); state['temporary_files_removed'] = True
            receipt = feature.publication(work, out, state, resources(), context, 'a'*64, draft_snapshot=draft)
            arrays, meta = feature.load_features(out/'expert-features.npz', receipt['feature_file_sha256'],
                out/'execution-receipt.json', receipt['execution_receipt_sha256'], state['bindings'], expected_origin=feature.SIM)
            packet = feature.bound_packet(arrays, meta)
            expected = arrays['features'][:7].mean(0)
            self.assertTrue(np.array_equal(feature.head.pool_bound_features(packet, packet['identity']), expected))
            self.assertFalse(packet['real_fit_allowed']); self.assertEqual(meta['type_status'], 'unknown')
            with self.assertRaisesRegex(feature.FeatureRejected, 'execution_receipt_identity'):
                feature.load_features(out/'expert-features.npz', receipt['feature_file_sha256'],
                    out/'execution-receipt.json', receipt['execution_receipt_sha256'], state['bindings'])
            with self.assertRaises(FileExistsError): feature.write_json(out/'execution-receipt.json', {})

    def test_prepared_corruption_refuses_before_encoder(self):
        for mode in ('values', 'coords', '250_series', '250_study', 'max', 'mode', 'geometry', 'report', 'nan'):
            context, capture = fixture(); state = feature.initial_state(); encoder = unittest.mock.Mock()
            if mode == 'values': capture['patches'][0, 0] += 1
            elif mode == 'coords': capture['coordinates'][0, 0] += 1
            elif mode == '250_series': capture['batch']['series_cu_seqlens'][1] = 250
            elif mode == '250_study': capture['batch']['study_cu_seqlens'][1] = 250
            elif mode == 'max': capture['batch']['series_max_len'] = 250
            elif mode == 'mode': capture['batch']['mode'] = ['ct']
            elif mode == 'geometry': capture['processed_affine'][0, 3] += 1
            elif mode == 'report': capture['prepared'] = dict(capture['prepared'], token_coordinates_sha256='2'*64)
            else: capture['patches'][0, 0] = np.nan
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(feature.FeatureRejected):
                    feature.run_pipeline(context, Path(tmp), state, prepare=lambda *a, cap=capture: cap, encode=encoder, origin=feature.SIM)
                encoder.assert_not_called(); self.assertFalse(state['encoder_constructed'])

    def test_preflight_patient_scope_gates_and_implementation(self):
        for mode in ('patient', 'alias', 'sealed', 'split', 'gate', 'label', 'forward', 'cleanup', 'count', 'impl', 'support'):
            context, _ = fixture(); report = context['report']
            if mode in ('patient', 'alias', 'sealed'): report['case'] = {'patient':'VS-SEG-005', 'alias':'case_004', 'sealed':'VS-SEG-240'}[mode]
            elif mode == 'split': report['source_witness']['split'] = 'val'
            elif mode == 'gate': report['preparation'] = 'NOT_RUN'
            elif mode == 'label': report['label_qualification']['tier'] = 'CASE_LEVEL_CLASS_ONLY'
            elif mode == 'forward': report['encoder_forwards'] = 1
            elif mode == 'cleanup': report['resources']['cleanup_confirmed'] = False
            elif mode == 'count': report['attempted_cases'] = 2
            elif mode == 'impl': report['implementation_sha256']['experiments/p5_expert_target_input.py'] = 'a'*64
            else: report['prepared']['support_coverage']['oracle_support_complete'] = False
            with self.subTest(mode=mode), self.assertRaises(feature.FeatureRejected): feature.validate_preflight(report)
        feature.validate_preflight(fixture()[0]['report'])

    def test_reference_context_pinned_roundtrip_and_wrong_registry(self):
        context, _ = fixture(); witness = context['report']['source_witness']; registry = {'schema': feature.target.LABEL_SCHEMA,
            'scope': 'DEVELOPER_LABEL_COMPONENT_NOT_TRAINING_OR_PRODUCT_APPROVAL', 'entries': {feature.CASE: label(witness)}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); registry_pin = feature.write_json(root/'registry.json', registry)
            bindings = context['reference_meta']['bindings']; bindings['registry_sha256'] = registry_pin
            artifact = feature.target.save_reference(root/'reference.npz', context['mask'], bindings)
            artifact.update(persisted_and_reread=True)
            report = context['report']; report.update(reference_artifact=artifact, registry_sha256=registry_pin)
            report_pin = feature.write_json(root/'preflight.json', report)
            paths = {k: root/(k+'.json') for k in feature.PINS}; paths['reference'] = root/'reference.npz'
            pins = dict(context['pins'], registry=registry_pin, reference=artifact['file_sha256'], preflight=report_pin)
            with patch.object(feature.target, 'source_inputs', return_value=({'records': [context['record']]}, {})):
                result = feature.load_context(paths, pins)
                self.assertEqual(result['report']['case'], feature.CASE)
                wrong = dict(pins, registry='0'*64)
                with self.assertRaises(feature.target.TargetRejected): feature.load_context(paths, wrong)
                registry['entries'][feature.CASE]['tier'] = 'CASE_LEVEL_CLASS_ONLY'
                (root/'registry.json').unlink(); bad = feature.write_json(root/'registry.json', registry)
                with self.assertRaises(feature.FeatureRejected): feature.load_context(paths, dict(pins, registry=bad))

    def test_safe_feature_archive_shape_size_pickle_snapshot_and_bad_flags(self):
        context, capture = fixture(); bindings = feature.feature_bindings(context, capture)
        arrays = {'features': np.ones((254, 768), np.float32), 'coordinates': capture['coordinates'],
            'lesion_indices': np.arange(7, dtype=np.int64), 'control_indices': np.arange(7, 14, dtype=np.int64)}
        meta = {'bindings': bindings, 'contract': feature.head.contract()}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'features.npz'; pin, _ = feature.write_arrays(path, arrays, meta)
            snapshot = path.read_bytes(); original = feature.target.snapshot
            def swapped(*args):
                value = original(*args); path.write_bytes(b'changed'); return value
            with patch.object(feature.target, 'snapshot', side_effect=swapped):
                loaded, _ = feature.read_arrays(path, pin, bindings)
                self.assertTrue(np.array_equal(loaded['features'], arrays['features']))
            with self.assertRaises(feature.target.TargetRejected): feature.read_arrays(path, pin, bindings)
            path.write_bytes(snapshot)
            bad = dict(bindings, patient_id='VS-SEG-240')
            with self.assertRaises(feature.FeatureRejected): feature.read_arrays(path, pin, bad)
            for mode in ('shape', 'nan', 'indices', 'overlap'):
                candidate = copy.deepcopy(arrays)
                if mode == 'shape': candidate['features'] = candidate['features'][:, :767]
                elif mode == 'nan': candidate['features'][0, 0] = np.nan
                elif mode == 'indices': candidate['lesion_indices'][0] = 254
                else: candidate['control_indices'][0] = 0
                with self.subTest(mode=mode), self.assertRaises(feature.FeatureRejected): feature.validate_arrays(candidate, bindings)
            # Header declares an enormous allocation with no matching payload.
            data = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(snapshot)) as z, zipfile.ZipFile(data, 'w') as out:
                for name in z.namelist():
                    raw = z.read(name)
                    if name == 'features.npy':
                        header = io.BytesIO(); np.lib.format.write_array_header_1_0(header,
                            {'descr':'<f4', 'fortran_order':False, 'shape':(10**12, 768)})
                        raw = header.getvalue()
                    out.writestr(name, raw)
            path.write_bytes(data.getvalue())
            with self.assertRaisesRegex(feature.FeatureRejected, 'npy_shape'): feature.read_arrays(path, feature.target.sha(data.getvalue()), bindings)

    def test_execution_failures_retain_preparation_and_forward_progress(self):
        for stage in ('prepare', 'encoder', 'save', 'reopen'):
            context, capture = fixture(); state = feature.initial_state()
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                prepare = unittest.mock.Mock(side_effect=RuntimeError('fixture')) if stage == 'prepare' else lambda *a, cap=capture: cap
                encode = unittest.mock.Mock(side_effect=RuntimeError('fixture')) if stage == 'encoder' else mock_encoder
                patch_name = 'write_arrays' if stage == 'save' else 'read_arrays'
                with patch.object(feature, patch_name, side_effect=OSError('fixture')) if stage in ('save', 'reopen') else unittest.mock.patch.dict({}, {}):
                    try: feature.run_pipeline(context, work, state, prepare=prepare, encode=encode, origin=feature.SIM)
                    except Exception as exc: feature.stopped(state, exc)
                self.assertEqual(state['status'], 'STOPPED_FEATURE_EXECUTION')
                self.assertEqual(state['preparation'], 'FAILED' if stage == 'prepare' else 'PASS')
                if stage in ('save', 'reopen'):
                    self.assertEqual(state['encoder_forwards'], 1); self.assertEqual(state['feature_save'], 'FAILED')
                else: self.assertEqual(state['encoder_forwards'], 0)

    def test_monitor_failure_never_publishes_and_parent_denominator(self):
        context, _ = fixture()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'new'/'report.json'; request = {'run_output': str(output)}
            failed = dict(resources(), status='STOP_MONITOR', child_launched=False, sample_count=0)
            with patch.object(feature, 'read_request', return_value=(request, context)), \
                 patch('remind_mr_input_preflight.supervise', return_value=failed):
                self.assertEqual(feature.parent(Path(tmp)/'request.json', '1'*64), 1)
                result = json.loads(output.read_bytes())
                self.assertEqual([result[k] for k in ('planned_cases', 'attempted_cases', 'not_run_cases', 'failed_cases')], [1, 0, 1, 0])
                self.assertEqual(result['encoder_forwards'], 0); self.assertTrue(result['temporary_files_removed'])
                self.assertFalse((output.parent/'expert-features.npz').exists())
                with self.assertRaisesRegex(feature.FeatureRejected, 'output_exists'): feature.parent(Path(tmp)/'request.json', '1'*64)

    def test_request_build_reads_no_pixels_weights_and_contains_executable_argv(self):
        context, _ = fixture()
        spec = {'schema': 'PROTOCOL_SIMULATION', 'authorized': False, 'encoder_forwards': 0}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'request'/'request.json'; out = Path(tmp)/'future-run'/'report.json'
            with patch.object(feature, 'execution_spec', return_value=spec), \
                 patch.object(feature, 'prepare_fixed', side_effect=AssertionError('no MR read')), \
                 patch.object(feature, 'encode_real', side_effect=AssertionError('no model')):
                value = feature.build_request(context, path, out)
                self.assertIn('--execute-single-encoder', value['actual_future_argv'])
                self.assertEqual(feature.digest(path), value['request_sha256'])
                self.assertEqual(value['new_preprocessing_runs'], 0); self.assertFalse(out.parent.exists())
                with self.assertRaises(feature.FeatureRejected): feature.build_request(context, path, out)
        with patch.object(sys, 'argv', ['runner', '--case', feature.CASE]), self.assertRaises(SystemExit): feature.main()

    def test_clean_environment_public_cli_starts_without_model(self):
        env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        for args, expected in ((['--help'], 0), ([], 2)):
            result = subprocess.run([sys.executable, str(Path(feature.__file__).resolve()), *args],
                cwd=feature.ROOT, env=env, capture_output=True, text=True, timeout=30, check=False)
            self.assertEqual(result.returncode, expected, result.stderr)
            self.assertNotIn('ModuleNotFoundError', result.stderr)

    def test_bad_weights_rejected_before_builder_or_load(self):
        _, capture = fixture(); state = feature.initial_state()
        # An empty torch module proves rejection needs no tensor/model operation.
        with patch.dict(sys.modules, {'torch': types.ModuleType('torch')}), \
             patch.object(feature, 'pinned_json', return_value={}), patch.object(feature, 'digest', return_value='0'*64), \
             patch('neurovfm_cpu_encoder_probe._build_cpu_class') as build:
            with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(feature.FeatureRejected, 'weights_sha'):
                feature.encode_real(capture, Path(tmp), state)
            build.assert_not_called(); self.assertEqual(state['encoder_attempts'], 0)

    def test_publication_monitor_cleanup_scope_and_metadata_tampering(self):
        context, capture = fixture(); state = feature.initial_state()
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)/'work'; work.mkdir(); output = Path(tmp)/'out'; output.mkdir()
            feature.run_pipeline(context, work, state, prepare=lambda *a: capture, encode=mock_encoder, origin=feature.SIM)
            draft = feature.target.snapshot(work/'draft-features.npz', state['draft_file_sha256'], feature.LIMIT)
            with self.assertRaisesRegex(feature.FeatureRejected, 'temporary_cleanup'):
                feature.publication(work, output, state, resources(), context, 'a'*64, draft_snapshot=draft)
            shutil.rmtree(work); state['temporary_files_removed'] = True
            for mode in ('cleanup', 'rss', 'count', 'forward', 'binding'):
                r = resources(); s = copy.deepcopy(state)
                if mode == 'cleanup': r['cleanup_confirmed'] = False
                elif mode == 'rss': r['peak_group_rss_bytes'] = feature.RESOURCE['rss_stop_bytes']
                elif mode == 'count': r['sample_count'] = 0
                elif mode == 'forward': s['encoder_forwards'] = 0
                else: s['bindings']['registry_sha256'] = '0'*64
                with self.subTest(mode=mode), self.assertRaises((feature.FeatureRejected, feature.target.TargetRejected)):
                    feature.publication(work, output, s, r, context, 'a'*64, draft_snapshot=draft)
            receipt = feature.publication(work, output, state, resources(), context, 'a'*64, draft_snapshot=draft)
            arrays, meta = feature.read_arrays(output/'expert-features.npz', receipt['feature_file_sha256'], state['bindings'])
            meta['real_fit_allowed'] = True
            candidate = output/'changed.npz'; pin, _ = feature.write_arrays(candidate, arrays, meta)
            with self.assertRaisesRegex(feature.FeatureRejected, 'unapproved_qualification'):
                feature.load_features(candidate, pin, output/'execution-receipt.json', receipt['execution_receipt_sha256'],
                    state['bindings'], expected_origin=feature.SIM)

    def test_timeout_intent_only_preserves_attempt_and_unknown_completion(self):
        context, _ = fixture()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'new'/'report.json'; request = {'run_output': str(output)}
            def timeout(command, work, **kw):
                feature.write_json(work/'forward-intent.json', {'case': feature.CASE, 'attempt': 1,
                    'request_sha256': 'a'*64, 'origin': feature.SIM})
                return dict(resources(), status='STOP_TIMEOUT')
            with patch.object(feature, 'read_request', return_value=(request, context)), \
                 patch('remind_mr_input_preflight.supervise', side_effect=timeout):
                self.assertEqual(feature.parent(Path(tmp)/'request.json', 'a'*64), 1)
            result = json.loads(output.read_bytes())
            self.assertTrue(result['forward_intent_exists']); self.assertEqual(result['forward_intents'], 1)
            self.assertEqual(result['encoder_attempts'], 1); self.assertEqual(result['encoder_forwards'], 0)
            self.assertEqual(result['forward_completion'], 'UNKNOWN_NO_FINAL_RECEIPT')
            self.assertEqual(result['failure_stage'], 'ENCODER_FORWARD'); self.assertEqual(result['failed_cases'], 1)
            self.assertFalse((output.parent/'execution-receipt.json').exists())

    def test_timeout_checkpoint_keeps_passed_source_and_interrupted_preparation(self):
        context, _ = fixture()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'new'/'report.json'; request = {'run_output': str(output)}
            def timeout(command, work, **kw):
                state = feature.initial_state()
                state.update(request_sha256='a'*64, origin=feature.SIM, source_snapshot='PASS', source_grid='PASS',
                    stage='OFFICIAL_PREPARATION', preparation='RUNNING')
                feature.checkpoint(work, state)
                return dict(resources(), status='STOP_RSS')
            with patch.object(feature, 'read_request', return_value=(request, context)), \
                 patch('remind_mr_input_preflight.supervise', side_effect=timeout):
                self.assertEqual(feature.parent(Path(tmp)/'request.json', 'a'*64), 1)
            state = json.loads(output.read_bytes())
            self.assertEqual(state['failure_stage'], 'OFFICIAL_PREPARATION')
            self.assertEqual(state['source_grid'], 'PASS'); self.assertEqual(state['preparation'], 'INTERRUPTED')
            self.assertEqual(state['encoder'], 'NOT_RUN'); self.assertEqual(state['encoder_attempts'], 0)

    def test_cleanup_failure_never_issues_final_loadable_artifact(self):
        context, capture = fixture()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'new'/'report.json'; request = {'run_output': str(output)}
            def complete(command, work, **kw):
                state = feature.initial_state(); state['request_sha256'] = 'a'*64
                feature.run_pipeline(context, work, state, prepare=lambda *a: capture, encode=mock_encoder, origin=feature.SIM)
                feature.write_json(work/'result.json', state)
                return resources()
            with patch.object(feature, 'read_request', return_value=(request, context)), \
                 patch('remind_mr_input_preflight.supervise', side_effect=complete), \
                 patch.object(feature.shutil, 'rmtree', side_effect=OSError('explicit cleanup fixture')):
                self.assertEqual(feature.parent(Path(tmp)/'request.json', 'a'*64), 1)
            result = json.loads(output.read_bytes())
            self.assertEqual(result['status'], 'STOP_CLEANUP'); self.assertFalse(result['temporary_files_removed'])
            self.assertEqual(result['encoder_forwards'], 1); self.assertEqual(result['failed_cases'], 1)
            self.assertFalse((output.parent/'expert-features.npz').exists())
            self.assertFalse((output.parent/'execution-receipt.json').exists())

    def test_cancel_and_supervisor_exception_preserve_unknowns_and_scene(self):
        for exc in (KeyboardInterrupt(), RuntimeError('explicit supervisor fixture')):
            context, _ = fixture()
            with self.subTest(exception=type(exc).__name__), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp)/'new'/'report.json'; request = {'run_output': str(output)}
                with patch.object(feature, 'read_request', return_value=(request, context)), \
                     patch('remind_mr_input_preflight.supervise', side_effect=exc):
                    self.assertEqual(feature.parent(Path(tmp)/'request.json', 'a'*64), 1)
                state = json.loads(output.read_bytes())
                self.assertIn(state['status'], ('STOP_CANCELLED', 'STOP_SUPERVISOR_EXCEPTION'))
                self.assertIsNone(state['attempted_cases']); self.assertIsNone(state['failed_cases'])
                self.assertIsNone(state['not_run_cases']); self.assertEqual(state['unknown_attempted_cases'], 1)
                self.assertFalse(state['temporary_files_removed']); self.assertFalse(state['resources']['cleanup_confirmed'])
                self.assertEqual(len(list(output.parent.glob('expert-features-*'))), 1)
                self.assertFalse((output.parent/'expert-features.npz').exists())


if __name__ == '__main__':
    unittest.main()
