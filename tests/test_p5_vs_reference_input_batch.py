"""Protocol simulations and fault injection, never real image preparation/forward."""
import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pydicom
from test_p5_expert_target_input import label, source_fixture

from experiments import p5_vs_reference_input_batch as batch
from study_data import SeriesVolume


def context(patient='VS-SEG-005'):
    series, rt, _, _ = source_fixture()
    headers = [copy.deepcopy(d) for d in series.datasets]
    for d in headers: d.PatientID = patient
    rt.PatientID = patient
    series = SeriesVolume.from_datasets(headers)
    w = batch.target.bind_headers(headers, rt, patient, 'TV')
    w.update(patient_id=patient, source_dataset='TCIA_Vestibular_Schwannoma_SEG',
             split='train' if patient <= 'VS-SEG-013' else 'validation', reference_spec_version=batch.target.RASTER)
    images = {}
    for i, d in enumerate(headers):
        stream = io.BytesIO(); pydicom.dcmwrite(stream, d, enforce_file_format=True)
        images[str(i)] = stream.getvalue()
    records = {p: {'patient_id': p, 'split': 'train' if p <= 'VS-SEG-013' else 'validation'} for p in batch.CASES}
    entries = {patient: label(w)}
    contract = {'records': records, 'index': {}, 'pins': dict(batch.PINS),
                'paths': {k: '/PROTOCOL_FIXTURE/'+k for k in batch.PINS},
                'original': {'entries': entries}, 'registry': {'entries': copy.deepcopy(entries)}}
    return contract, series, rt, w, images


def prepared(mask):
    return {'support_coverage': {'support_patch_count': 2, 'independent_oracle_aabb_patch_count': 2,
        'oracle_support_complete': True, 'raw_support_clipped': False, 'conservative_extra_beyond_oracle': 0,
        'source_voxels': int(mask.sum()), 'source_corners_checked': 8*int(mask.sum()),
        'oracle_max_physical_error_mm': 0., 'maximum_outward_corner_displacement_mm': 0.},
        'source_loaded_corner_error_mm': 0., 'recovery': {'recovered_tokens': 8,
        'all_candidate_footprints': 2, 'all_candidate_footprints_covered': True,
        'default_patch_values_bit_identical': True}, 'reference_token_indices': [0, 1],
        'control_token_indices': [2, 3], 'token_coordinates_sha256': 'a'*64,
        'selected_patch_values_sha256': 'b'*64}


def ready(work, *, modify_series=None, modify_rt=None, prepare=None):
    contract, series, rt, w, images = context()
    if modify_series: series = modify_series(series)
    if modify_rt:
        modify_rt(rt, w)
        contract['original']['entries']['VS-SEG-005'] = label(w)
        contract['registry']['entries']['VS-SEG-005'] = label(w)
    state = batch.initial_card('VS-SEG-005', 'train')
    def reader(folder, counts):
        counts.append(4); return SimpleNamespace(series=[series])
    with patch.object(batch.target, 'header_witness', return_value=(w, series.datasets, rt, images)):
        batch.prepare_one(contract, 'VS-SEG-005', work, state, reader=reader,
            prepare=prepare or (lambda s, mask, folder: prepared(mask)), protocol_simulation=True)
    return contract, state


def resource(status='COMPLETED', **kwargs):
    return dict(status=status, child_launched=True, cleanup_confirmed=True,
                sample_count=3, peak_group_rss_bytes=100000, **kwargs)


class BatchTests(unittest.TestCase):
    def test_oblique_reference_roundtrip_parent_anchor_and_no_model(self):
        import torch
        with tempfile.TemporaryDirectory() as tmp, patch.object(torch, 'load') as weights, \
             patch('neurovfm_cpu_encoder_probe._build_cpu_class') as encoder, \
             patch('neurovfm_cpu_head_probe._load_official_head') as head:
            work = Path(tmp); contract, state = ready(work)
            raw = batch.reference_snapshot(work, state, contract, 'VS-SEG-005')
            self.assertTrue(raw); self.assertEqual(state['rasterization']['reference_voxels'], 12)
            self.assertEqual(state['origin'], 'PROTOCOL_SIMULATION')
            self.assertFalse(state['safe_input_ready'])
            weights.assert_not_called(); encoder.assert_not_called(); head.assert_not_called()

    def test_parent_rejects_cross_case_registry_version_geometry_and_incomplete_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp); contract, valid = ready(work)
            for mode in ('patient', 'registry', 'original_registry', 'author_package', 'reference_version',
                         'source_witness', 'geometry', 'shape', 'frame', 'missing_stage', 'missing_prepared',
                         'mask_count', 'bad_coverage', 'missing_qualification'):
                state = copy.deepcopy(valid)
                bindings = state['reference_artifact']['bindings']
                if mode == 'patient': bindings['patient_id'] = 'VS-SEG-004'
                elif mode in ('registry', 'original_registry', 'author_package', 'source_witness'):
                    bindings[mode+'_sha256'] = 'f'*64
                elif mode == 'reference_version': bindings['reference_version'] = 'f'*64
                elif mode == 'geometry': state['source_grid_evidence']['geometry_binding']['affine_lps'][0][3] += 100
                elif mode == 'shape': bindings['shape_zyx'][0] += 1
                elif mode == 'frame': state['source_grid_evidence']['identities']['FrameOfReferenceUID'] = '1.2.999'
                elif mode == 'missing_stage': state['preparation'] = 'NOT_RUN'
                elif mode == 'missing_prepared': state.pop('prepared')
                elif mode == 'mask_count': state['rasterization']['reference_voxels'] += 1
                elif mode == 'bad_coverage': state['prepared']['support_coverage']['source_voxels'] += 1
                else: state.pop('label_qualification')
                with self.subTest(mode=mode), self.assertRaises((batch.BatchRejected, KeyError)):
                    batch.reference_snapshot(work, state, contract, 'VS-SEG-005')

    def test_exact_original_004_artifact_cannot_be_published_as_005(self):
        """PROTOCOL_FAULT_INJECTION: read immutable reviewed cache, no re-prepare."""
        source = batch.CACHE_DIR/'source-grid-reference.npz'
        report = batch.CACHE_DIR/'report.json'
        if not source.is_file() or not report.is_file(): self.skipTest('optional reviewed local cache unavailable')
        cache = batch.target.json_pin(report, batch.feature.PINS['preflight'])
        raw = batch.target.snapshot(source, batch.feature.PINS['reference'], 256*1024**2)
        contract, *_ = context()
        def fake_supervisor(command, work, **limits):
            _, state = ready(work)
            (work/'source-grid-reference.npz').write_bytes(raw)
            state.update(origin='REAL_LOCAL_INPUT_PREPARATION', reference_artifact=cache['reference_artifact'])
            batch.write_json(work/'result.json', state)
            return resource()
        with tempfile.TemporaryDirectory() as tmp:
            state = batch.run_case(contract, 'VS-SEG-005', Path(tmp)/'005', supervisor=fake_supervisor)
            self.assertEqual(state['status'], 'FAILED_INPUT')
            self.assertFalse(state['safe_input_ready']); self.assertFalse(state['new_success'])
            self.assertFalse((Path(tmp)/'005/source-grid-reference.npz').exists())
            self.assertEqual(state['error_type'], 'BatchRejected')

    def test_source_identity_affine_rescale_and_topology_fail_in_actual_preparation(self):
        def bad_affine(s):
            a = s.affine.copy(); a[0, 3] += 100; return replace(s, affine=a)
        def bad_binding(s):
            b = copy.deepcopy(s.source_binding); b['series_uid'] = '1.2.999'; return replace(s, source_binding=b)
        def bad_rescale(s):
            s.datasets[0].RescaleSlope = 2; return s
        for mode, mutate in (('affine', bad_affine), ('binding', bad_binding), ('rescale', bad_rescale)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
                ready(Path(tmp), modify_series=mutate)
        def xor(rt, w): rt.ROIContourSequence[0].ContourSequence[0].ContourGeometricType = 'CLOSEDPLANAR_XOR'
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(ValueError, 'unsupported_xor'):
            ready(Path(tmp), modify_rt=xor)

    def test_prepared_budget_control_default_digest_and_physical_negatives(self):
        valid = prepared(np.ones((1, 1, 12), np.uint8))
        for mode in ('count', 'C', 'clip', 'oracle', 'default', 'overlap', 'duplicate', 'index', 'hash', 'nan', 'corners'):
            p = copy.deepcopy(valid)
            if mode == 'count': p['recovery']['recovered_tokens'] = 513
            elif mode == 'C': p['recovery']['all_candidate_footprints'] = 1
            elif mode == 'clip': p['support_coverage']['raw_support_clipped'] = True
            elif mode == 'oracle': p['support_coverage']['oracle_support_complete'] = False
            elif mode == 'default': p['recovery']['default_patch_values_bit_identical'] = False
            elif mode == 'overlap': p['control_token_indices'] = [0, 3]
            elif mode == 'duplicate': p['control_token_indices'] = [2, 2]
            elif mode == 'index': p['control_token_indices'] = [2, 8]
            elif mode == 'hash': p['selected_patch_values_sha256'] = 'not-a-hash'
            elif mode == 'nan': p['source_loaded_corner_error_mm'] = float('nan')
            else: p['support_coverage']['source_corners_checked'] -= 1
            with self.subTest(mode=mode), self.assertRaises(batch.BatchRejected): batch.validate_prepared(p, 12)

    def test_source_frames_must_retain_pixel_fingerprints_even_when_digest_is_recomputed(self):
        for mode in ('pixels', 'dtype', 'rescale', 'hash', 'object', 'complex', 'bad_rescale'):
            def mutate(series, mode=mode):
                source = copy.deepcopy(series.source_binding)
                for frame in source['frames']:
                    if mode in ('pixels', 'dtype', 'rescale'): frame.pop(mode)
                    elif mode == 'hash': frame['pixels'] = 'x'*64
                    elif mode == 'object': frame['dtype'] = '|O'
                    elif mode == 'complex': frame['dtype'] = '<c16'
                    else: frame['rescale'] = [2, 1]
                source['digest'] = batch.target.jd({k: v for k, v in source.items() if k != 'digest'})
                return replace(series, source_binding=source)
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises((ValueError, KeyError)): ready(Path(tmp), modify_series=mutate)
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp); contract, state = ready(work)
                fake = mutate(replace(context()[1], source_binding=state['source_grid_evidence']['source_binding']))
                state['source_grid_evidence']['source_binding'] = fake.source_binding
                with self.subTest(parent_mode=mode), self.assertRaises((ValueError, KeyError)):
                    batch.reference_snapshot(work, state, contract, 'VS-SEG-005')

    def test_simulated_parent_success_and_failed_preparation_preserve_reference(self):
        for fail in (False, True):
            def fake_supervisor(command, work, fail=fail, **limits):
                self.assertEqual(limits, {'timeout': 900, 'rss_limit': 12*1024**3})
                _, state = ready(work)
                if fail:
                    state.update(stage='OFFICIAL_INPUT_PREPARATION', preparation='RUNNING')
                    batch.record_failure(state, batch.BatchRejected('PROTOCOL_PREPARATION_FAILURE'))
                batch.write_json(work/'result.json', state)
                return resource()
            with self.subTest(failure=fail), tempfile.TemporaryDirectory() as tmp:
                contract, *_ = context(); destination = Path(tmp)/'005'
                state = batch.run_case(contract, 'VS-SEG-005', destination, supervisor=fake_supervisor)
                self.assertEqual(state['status'], 'FAILED_INPUT' if fail else 'PROTOCOL_SIMULATION_INPUT_PASS')
                self.assertFalse(state['safe_input_ready']); self.assertFalse(state['new_success'])
                self.assertFalse(state['stop_batch']); self.assertTrue(state['temporary_files_removed'])
                name = 'failed-input-reference-evidence.npz' if fail else 'source-grid-reference.npz'
                self.assertTrue((destination/name).is_file())

    def test_timeout_cancel_missing_receipt_and_cleanup_fail_stop(self):
        for mode in ('timeout', 'cancel', 'supervisor', 'missing', 'cleanup', 'no_samples'):
            def fake_supervisor(command, work, mode=mode, **limits):
                if mode == 'cancel': raise KeyboardInterrupt
                if mode == 'supervisor': raise RuntimeError('protocol supervisor')
                if mode == 'missing': return resource()
                _, state = ready(work)
                if mode == 'timeout':
                    state.update(status='NOT_RUN', stage='OFFICIAL_INPUT_PREPARATION', preparation='RUNNING')
                batch.checkpoint(work, state)
                r = resource('STOP_TIMEOUT' if mode == 'timeout' else 'COMPLETED')
                if mode == 'cleanup': r['cleanup_confirmed'] = False
                if mode == 'no_samples': r['sample_count'] = 0
                return r
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                contract, *_ = context(); destination = Path(tmp)/'005'
                state = batch.run_case(contract, 'VS-SEG-005', destination, supervisor=fake_supervisor)
                self.assertTrue(state['stop_batch']); self.assertFalse(state['safe_input_ready'])
                self.assertFalse(state['new_success'])
                self.assertFalse((destination/'source-grid-reference.npz').exists())
                if mode == 'timeout': self.assertEqual(state['preparation'], 'INTERRUPTED')
                if mode in ('supervisor', 'cancel'): self.assertIsNone(state['new_attempted'])

    def test_fixed_denominators_local_failure_continues_resource_stop_does_not(self):
        contract, *_ = context()
        for stop in (False, True):
            calls = []
            def runner(c, patient, destination, calls=calls, stop=stop):
                calls.append(patient)
                return dict(batch.initial_card(patient, c['records'][patient]['split']),
                    new_attempted=True, new_success=False, status='STOP_TIMEOUT' if stop else 'FAILED_INPUT', stop_batch=stop)
            def cache(c): return dict(case=batch.CASES[0], status='CACHED_REVIEWED_INPUT_REUSED', new_attempted=False)
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)/'batch/report.json'
                self.assertEqual(batch.run_batch(contract, out, case_runner=runner, cache_reader=cache, protocol_simulation=True), 1)
                report = json.loads(out.read_text()); summary = report['summary']
                self.assertEqual(summary['total_cases'], 15); self.assertEqual(summary['cached_reused'], 1)
                self.assertEqual(summary['new_planned'], 14); self.assertEqual(summary['new_success'], 0)
                self.assertEqual(len(calls), 1 if stop else 14)
                self.assertEqual(summary['new_not_run'], 13 if stop else 0)
                with self.assertRaises(batch.BatchRejected):
                    batch.run_batch(contract, out, case_runner=runner, cache_reader=cache)

    def test_cache_failure_never_falls_back_to_new_case_or_original_pixels(self):
        contract, *_ = context()
        with tempfile.TemporaryDirectory() as tmp, patch.object(batch.target, 'header_witness') as source:
            runner = unittest.mock.Mock()
            with self.assertRaises(ValueError):
                batch.run_batch(contract, Path(tmp)/'batch/report.json', case_runner=runner,
                    cache_reader=lambda c: (_ for _ in ()).throw(ValueError('PROTOCOL_BAD_CACHE')))
            runner.assert_not_called(); source.assert_not_called()

    def test_receipt_cannot_grant_parent_authority_or_bypass_safe_npz(self):
        for mode in ('resources', 'temporary_files_removed', 'new_success', 'stop_batch',
                     'safe_input_ready', 'missing_final', 'npz_corrupt', 'wrong_sha'):
            def fake_supervisor(command, work, mode=mode, **limits):
                _, state = ready(work)
                if mode == 'npz_corrupt': (work/'source-grid-reference.npz').write_bytes(b'PROTOCOL_BAD_NPZ')
                elif mode == 'wrong_sha': state['reference_artifact']['file_sha256'] = 'e'*64
                elif mode not in ('missing_final',): state[mode] = True
                if mode == 'missing_final': batch.checkpoint(work, state)
                else: batch.write_json(work/'result.json', state)
                return resource()
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                contract, *_ = context(); destination = Path(tmp)/'005'
                state = batch.run_case(contract, 'VS-SEG-005', destination, supervisor=fake_supervisor)
                self.assertFalse(state['safe_input_ready']); self.assertFalse(state['new_success'])
                self.assertFalse((destination/'source-grid-reference.npz').exists())
                self.assertEqual(state['resources']['sample_count'], 3)
                if mode == 'missing_final': self.assertTrue(state['stop_batch'])

    def test_full_trusted_witness_and_alias_route_cannot_be_silently_replaced(self):
        contract, series, rt, witness, _ = context()
        for key, value in (('split', 'validation'), ('patient_id', 'VS-SEG-004'),
                           ('mr_archive_sha256', 'e'*64), ('source_header_geometry_sha256', 'e'*64)):
            changed = dict(witness, **{key: value})
            with self.subTest(key=key), self.assertRaises(batch.BatchRejected):
                batch.qualify(contract, 'VS-SEG-005', changed, series.datasets, rt)
        # Explicit adapter dispatch leaves the old strict TV qualifier intact.
        contract, series, rt, witness, _ = context('VS-SEG-008')
        contract.update(author={'scope': 'PROTOCOL_FIXTURE'}, original_raw=b'PROTOCOL_FIXTURE')
        with patch.object(batch.alias, 'qualify_alias', return_value={'development_component_qualified': True}) as routed, \
             patch.object(batch.target, 'qualify_label') as old:
            batch.qualify(contract, 'VS-SEG-008', witness, series.datasets, rt)
            routed.assert_called_once(); old.assert_not_called()
            self.assertEqual(routed.call_args.kwargs['original_registry_snapshot'], b'PROTOCOL_FIXTURE')

    def test_wrong_contract_pins_and_cli_flags_refused_without_model(self):
        with self.assertRaises(batch.BatchRejected): batch.load_contract({}, {})
        for flag in ([], ['--execute-model']):
            r = subprocess.run([sys.executable, str(Path(batch.__file__)), *flag], capture_output=True, text=True)
            self.assertEqual(r.returncode, 2)


if __name__ == '__main__': unittest.main()
