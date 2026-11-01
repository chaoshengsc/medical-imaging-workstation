"""Pure synthetic pre-forward guards; no weights or encoder calls."""
import copy
import itertools
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from test_remind_mr_grid_evidence import fixture

from experiments import neurovfm_lesion_feature_probe as probe


def data(view=0):
    mask = np.zeros((16, 32, 32), np.uint8)
    mask[1:4, 1:8, 1:12] = 1
    size = np.array([32, 32, 16])
    permutation = ((0, 1, 2), (1, 0, 2), (2, 1, 0))[view]
    shape = size[::-1][list(permutation)] // probe.PATCH
    coords = np.array(list(itertools.product(*(range(int(n)) for n in shape))), dtype=np.int64)
    return mask, np.eye(4), np.eye(4), size, view, coords


class LesionFeatureProbeTests(unittest.TestCase):
    def test_asymmetric_native_patch_mapping_all_views(self):
        expected = ({(0, 0, 0)}, {(0, 0, 0), (1, 0, 0)}, {(0, 0, 0), (1, 0, 0), (2, 0, 0)})
        for view in (0, 1, 2):
            args = data(view)
            lesion, control, info = probe.token_partition(*args)
            self.assertEqual({tuple(args[-1][i]) for i in lesion}, expected[view])
            self.assertEqual(len(lesion), len(control))
            self.assertFalse(set(lesion) & set(control))
            self.assertEqual(info['source_candidate_voxels'], 231)
            self.assertFalse(info['voxelwise_inverse_available'])

    def test_patient_space_flip_and_error_bound(self):
        args = list(data())
        processed = np.diag([-1., 1, -1, 1]); processed[:3, 3] = [31, 0, 15]
        args[2] = processed
        lesion, _, info = probe.token_partition(*args)
        self.assertEqual({tuple(args[-1][i]) for i in lesion}, {(3, 0, 1)})
        self.assertLessEqual(info['max_centre_rounding_error_mm'], info['conservative_rounding_error_bound_mm'])
        self.assertEqual(probe.verify_loaded_lattice(args[1], args[1], args[0].shape), 0)
        wrong = args[1].copy(); wrong[0, 3] += .002
        with self.assertRaisesRegex(probe.ProbeRejected, 'loaded_patient_lattice_mismatch'):
            probe.verify_loaded_lattice(args[1], wrong, args[0].shape)

    def test_identity_guards_same_shape(self):
        headers, _ = fixture()
        expected = {f: str(getattr(headers[0], f)) for f in
                    ('PatientID', 'StudyInstanceUID', 'SeriesInstanceUID', 'FrameOfReferenceUID')}
        probe.validate_headers(headers, expected)
        for field in expected:
            bad = copy.deepcopy(headers)
            setattr(bad[2], field, 'other' if field == 'PatientID' else '1.9')
            with self.assertRaisesRegex(probe.ProbeRejected, 'source_identity_'):
                probe.validate_headers(bad, expected)

    def test_candidate_digest_stops_before_reading_source(self):
        with patch.object(probe, 'digest', return_value='wrong'), \
             patch('study_data.read_series_directory', side_effect=AssertionError('source read')):
            with self.assertRaisesRegex(probe.ProbeRejected, 'candidate_sha_mismatch'):
                probe.validated_candidate()

    def test_empty_outside_wrong_transform_and_zero_intersection(self):
        for mode in ('empty', 'crop', 'singular', 'nonfinite', 'zero_tokens', 'no_controls'):
            args = list(data())
            if mode == 'empty':
                args[0][:] = 0
            elif mode == 'crop':
                args[2][0, 3] = 100
            elif mode == 'singular':
                args[2][0, 0] = 0
            elif mode == 'nonfinite':
                args[2][1, 1] = np.nan
            elif mode == 'zero_tokens':
                args[-1] = args[-1][1:]
            else:
                args[-1] = args[-1][:1]
            with self.subTest(mode=mode), self.assertRaises(probe.ProbeRejected):
                probe.token_partition(*args)

    def test_child_candidate_rejection_prevents_model_construction(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work/'permit').touch()
            with patch.dict(probe.os.environ), \
                 patch('neurovfm_static_audit.audit', return_value={'all_checks_passed': True}), \
                 patch.object(probe, 'digest', return_value='wrong'), \
                 patch('neurovfm_cpu_encoder_probe._build_cpu_class') as builder:
                probe.child(work)
            builder.assert_not_called()
            result = probe.json.loads((work/'result.json').read_text())
            self.assertEqual(result['failure_code'], 'candidate_sha_mismatch')
            self.assertFalse(result['forward_completed'])
            self.assertFalse((work/'forward-intent.json').exists())

    def test_actual_candidate_entry_caps_120_slice_reader(self):
        from concurrent.futures import ThreadPoolExecutor

        import pydicom
        from pydicom.dataset import FileMetaDataset
        from pydicom.uid import ExplicitVRLittleEndian

        import study_data

        headers, _ = fixture()
        observed = []
        def pool(*args, **kwargs):
            observed.append(kwargs['max_workers'])
            return ThreadPoolExecutor(*args, **kwargs)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i in range(120):
                d = copy.deepcopy(headers[0])
                d.SOPInstanceUID = f'1.2.4.{i+1}'
                d.ImagePositionPatient = [0, 0, i]
                d.file_meta = FileMetaDataset()
                d.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
                d.BitsAllocated = 16; d.BitsStored = 16; d.HighBit = 15
                d.PixelRepresentation = 0; d.SamplesPerPixel = 1
                d.PhotometricInterpretation = 'MONOCHROME2'
                d.PixelData = np.arange(35, dtype=np.uint16).reshape(5, 7).tobytes()
                pydicom.dcmwrite(root/f'{i:03}.dcm', d, enforce_file_format=True)
            with patch.object(probe, 'DICOM', root), \
                 patch.object(probe, 'digest', return_value=probe.CANDIDATE_SHA), \
                 patch.object(study_data, 'ThreadPoolExecutor', side_effect=pool), \
                 patch('tumor_model_admission.default_vs_t1_candidate_identity_provider', return_value=None):
                with self.assertRaisesRegex(probe.ProbeRejected, 'candidate_identity_provider_rejected'):
                    probe.validated_candidate()
        self.assertTrue(observed)
        self.assertLessEqual(max(observed), 4)

    def test_recovery_preserves_default_values_and_recovers_lost_lesion(self):
        coords = np.array([[0, 0, i] for i in range(4)], dtype=np.int64)
        values = np.arange(16, dtype=np.float32).reshape(4, 4)
        selected, report = probe.recover_token_selection(values, coords, values[[0, 2]], coords[[0, 2]], coords[[1, 2]])
        self.assertEqual(selected.tolist(), [0, 1, 2])
        self.assertEqual(report['added_lesion_tokens'], 1)
        self.assertEqual(report['all_candidate_footprints'], 2)
        self.assertTrue(report['all_candidate_footprints_covered'])
        self.assertTrue(report['default_patch_values_bit_identical'])
        self.assertFalse(report['official_default_attention_context'])
        broken = values[[0, 2]].copy(); broken[0, 1] += 1
        with self.assertRaisesRegex(probe.ProbeRejected, 'default_patch_values_changed'):
            probe.recover_token_selection(values, coords, broken, coords[[0, 2]], coords[[1]])

    def test_recovery_budget_missing_coords_and_empty_lesion_fail(self):
        coords = np.array([[i, 0, 0] for i in range(513)], dtype=np.int64)
        values = np.zeros((513, 4), dtype=np.float32)
        with self.assertRaisesRegex(probe.ProbeRejected, 'recovered_token_budget_exceeded'):
            probe.recover_token_selection(values, coords, values, coords, coords[[0]])
        with self.assertRaisesRegex(probe.ProbeRejected, 'lesion_coord_missing_from_full'):
            probe.recover_token_selection(values[:2], coords[:2], values[:1], coords[:1], coords[[3]])
        with self.assertRaisesRegex(probe.ProbeRejected, 'recovery_empty_lesion'):
            probe.recover_token_selection(values[:2], coords[:2], values[:1], coords[:1], coords[:0])

    def test_physical_nearest_neighbor_footprints_match_centres(self):
        args = data()
        indices, _, _ = probe.token_partition(*args)
        actual, report = probe.nearest_neighbor_footprints(args[0], args[1], args[2], args[3], args[4])
        self.assertEqual(actual, {tuple(args[-1][i]) for i in indices})
        self.assertEqual(report['processed_foreground_voxels'], 231)
        # A sub-voxel tiny mask may vanish on a coarse physical sampling grid:
        # reject this rather than fabricate complete coverage.
        mask = np.zeros((4, 4, 4), np.uint8); mask[1, 1, 1] = 1
        processed = np.diag([4., 4., 4., 1.])
        with self.assertRaisesRegex(probe.ProbeRejected, 'nearest_neighbor_empty_candidate'):
            probe.nearest_neighbor_footprints(mask, np.eye(4), processed, (1, 1, 1), 0)

    def test_monitor_failure_cannot_call_encoder_or_mark_forward(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'new'/'report.json'
            with patch('remind_mr_input_preflight.supervise', return_value={
                    'status': 'STOP_MONITOR', 'cleanup_confirmed': True}), \
                 patch('neurovfm_cpu_encoder_probe._build_cpu_class') as builder:
                self.assertEqual(probe.parent(output), 1)
            builder.assert_not_called()
            result = probe.json.loads(output.read_text())
            self.assertFalse(result['forward_completed'])
            self.assertFalse(result['forward_attempt_intent_recorded'])

    def support_sample(self, source=None, processed=None, mask=None):
        import SimpleITK as sitk
        source = np.eye(4) if source is None else source
        processed = np.eye(4) if processed is None else processed
        if mask is None:
            mask = np.zeros((16, 32, 32), np.uint8); mask[4, 10, 15] = 1
        def image(shape, affine):
            img = sitk.Image(list(shape[::-1]), sitk.sitkUInt8)
            spacing = np.linalg.norm(affine[:3, :3], axis=0)
            img.SetSpacing(spacing.tolist()); img.SetDirection((affine[:3, :3]/spacing).ravel().tolist())
            img.SetOrigin(affine[:3, 3].tolist())
            return img
        loaded = image(mask.shape, source)
        actual_processed = image((16, 32, 32), processed)
        spacing = actual_processed.GetSpacing()
        view = 0 if len(set(spacing)) == 1 else 2-int(np.argmax(spacing))
        shape_dhw = np.array(actual_processed.GetSize())[::-1][list(((0, 1, 2), (1, 0, 2), (2, 1, 0))[view])]
        coords = np.array(list(itertools.product(*(range(int(n)) for n in shape_dhw//probe.PATCH))), dtype=int)
        sampled, _ = probe.nearest_neighbor_footprints(mask, source, processed, actual_processed.GetSize(), view, allow_empty=True)
        return [mask, source, processed, loaded, actual_processed, view, coords, sampled]

    def test_voxel_support_keeps_boundary_contacts_and_no_silent_clip(self):
        args = self.support_sample()
        support, report = probe.voxel_support_coverage(*args)
        self.assertTrue(any(c[2] == 1 for c in support))  # voxel centre is in W0; closure touches W1
        self.assertGreater(report['support_patch_count'], report['centre_patch_count'])
        self.assertEqual(report['source_corners_checked'], 8)
        self.assertLessEqual(report['maximum_outward_corner_displacement_mm'], 1e-6)
        self.assertFalse(report['raw_support_clipped'])
        mask = np.zeros((16, 32, 32), np.uint8); mask[0, 0, 0] = 1
        _, report = probe.voxel_support_coverage(*self.support_sample(mask=mask))
        self.assertGreater(report['numeric_envelopes_intersected_with_finite_grid'], 0)

    def test_support_includes_q_only_and_thin_nn_disappearance(self):
        source = np.diag([2., 1., 1., 1.]); source[0, 3] = 1.4
        mask = np.zeros((16, 32, 16), np.uint8); mask[4, 10, 7] = 1
        args = self.support_sample(source=source, mask=mask)
        support, report = probe.voxel_support_coverage(*args)
        centres = {tuple(c['patch_dhw']) for c in report['per_patch'] if c['has_centre']}
        self.assertTrue(args[-1]-centres)  # Q-only: legitimate NN centre crosses patch boundary
        self.assertTrue(args[-1] <= support)
        source = np.diag([.25, .25, .25, 1.])
        mask = np.zeros((16, 32, 32), np.uint8); mask[5, 6, 7] = 1
        args = self.support_sample(source=source, mask=mask)
        self.assertFalse(args[-1])
        support, report = probe.voxel_support_coverage(*args)
        self.assertTrue(support)
        self.assertEqual(report['nn_patch_count'], 0)
        with self.assertRaisesRegex(probe.ProbeRejected, 'nearest_neighbor_empty_candidate'):
            probe.nearest_neighbor_footprints(mask, source, np.eye(4), (32, 32, 16), 0)

    def test_support_oblique_aabb_and_independent_oracle_mismatches(self):
        theta = np.deg2rad(20)
        source = np.eye(4); source[:2, :2] = [[np.cos(theta), -np.sin(theta)], [np.sin(theta), np.cos(theta)]]
        source[0, 3] = 10
        args = self.support_sample(source=source)
        support, report = probe.voxel_support_coverage(*args)
        self.assertTrue(support)
        self.assertTrue(report['conservative_aabb_not_exact_intersection_volume'])
        for mode in ('affine', 'flip', 'spacing', 'view'):
            bad = list(args); bad[1] = args[1].copy(); bad[2] = args[2].copy()
            if mode == 'affine': bad[1][0, 3] += .002
            elif mode == 'flip': bad[1][0, 0] *= -1
            elif mode == 'spacing': bad[2][2, 2] = 2
            else: bad[5] = 1
            with self.subTest(mode=mode), self.assertRaises(probe.ProbeRejected):
                probe.voxel_support_coverage(*bad)
        # Centre is within the crop, but half of its physical voxel lies outside.
        source = np.eye(4); source[0, 3] = -.25
        mask = np.zeros((16, 32, 32), np.uint8); mask[4, 10, 0] = 1
        with self.assertRaisesRegex(probe.ProbeRejected, 'physical_support_outside_crop'):
            probe.voxel_support_coverage(*self.support_sample(source=source, mask=mask))

    def test_support_completeness_and_zero_forward_cli_guard(self):
        with self.assertRaisesRegex(probe.ProbeRejected, 'independent_oracle_support_missing'):
            probe.validate_support_sets({(0, 0, 0)}, set(), {(0, 0, 0)}, {(0, 0, 0), (0, 0, 1)})
        with self.assertRaisesRegex(probe.ProbeRejected, 'recovered_physical_support_incomplete'):
            probe.validate_support_sets({(0, 0, 0)}, set(), {(0, 0, 0)}, {(0, 0, 0)}, set())
        with self.assertRaisesRegex(probe.ProbeRejected, 'centre_or_nn_outside_support'):
            probe.validate_support_sets(set(), {(0, 0, 1)}, {(0, 0, 0)}, set())
        with patch.dict(probe.__dict__, {k:getattr(probe, k) for k in ('CASE', 'DICOM', 'CANDIDATE', 'CANDIDATE_SHA')}):
            with patch('sys.argv', ['probe', '--case', 'VS-SEG-240', '--recover-lesion-tokens',
                    '--coverage-contract', 'voxel-support-v2', '--output', '/tmp/unused']), \
                 patch.object(probe, 'parent', side_effect=AssertionError('launch')):
                with self.assertRaisesRegex(probe.ProbeRejected, 'new_forward_not_authorized'):
                    probe.main()

    def test_controls_and_output_guard(self):
        with self.assertRaisesRegex(probe.ProbeRejected, 'control_overlap'):
            probe.validate_groups([1, 2], [2, 3])
        with self.assertRaises(probe.ProbeRejected):
            probe.validate_groups([], [])
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)/'existing.json'; p.write_text('keep')
            with self.assertRaisesRegex(probe.ProbeRejected, 'output_exists'):
                probe.parent(p)
            self.assertEqual(p.read_text(), 'keep')


    def test_reviewed_report_refuses_tamper_before_source_or_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); bad = root/'bad.json'; bad.write_text('{}')
            with self.assertRaisesRegex(probe.ProbeRejected, 'reviewed_preflight_sha_mismatch'):
                probe.load_reviewed_preflight(bad)
            work = root/'work'; work.mkdir(); (work/'permit').touch()
            with patch.object(probe, 'validated_candidate') as source, \
                 patch('neurovfm_cpu_encoder_probe._build_cpu_class') as builder:
                probe.child(work, coverage_contract='voxel-support-v2', reviewed_preflight=bad)
            source.assert_not_called(); builder.assert_not_called()
            report = probe.json.loads((work/'result.json').read_text())
            self.assertEqual(report['failure_code'], 'reviewed_preflight_sha_mismatch')
            self.assertFalse((work/'forward-intent.json').exists())

    def test_reviewed_input_requires_every_fixed_identity_and_selection(self):
        report = {'candidate_sha256':'a', 'mask_sha256':'b', 'token_coordinates_sha256':'c',
            'selected_patch_values_sha256':'d', 'lesion_token_indices':[0], 'control_token_indices':[1],
            'model_assets':{'encoder':'e'}, 'support_coverage':{'contract':probe.SUPPORT_CONTRACT,
                'source_voxels':3, 'source_corners_checked':24, 'centre_patch_count':1,
                'nn_patch_count':1,'support_patch_count':1}, 'recovery':{'recovered_tokens':2},
            'mapping':{'lesion_tokens':1,'control_tokens':1}}
        binding = {'source_binding':'pin','source_geometry':'source','processed_geometry':'processed'}
        probe.verify_reviewed_input(report, copy.deepcopy(report), binding, binding)
        for field in report:
            actual = copy.deepcopy(report)
            if field == 'support_coverage': actual[field]['contract'] = 'bad'
            elif field in ('recovery','mapping'): actual[field] = {}
            else: actual[field] = 'bad'
            with self.subTest(field=field), self.assertRaises(probe.ProbeRejected):
                probe.verify_reviewed_input(report, actual, binding, binding)
        with self.assertRaisesRegex(probe.ProbeRejected, 'source_binding_changed'):
            probe.verify_reviewed_input(report, report, dict(binding, source_binding='changed'), binding)

    def feature_fixture(self):
        arrays = {'features':np.arange(4*768,dtype=np.float32).reshape(4,768),
            'coordinates':np.array([[0,0,i] for i in range(4)],dtype=np.int64),
            'lesion_indices':np.array([0,1],dtype=np.int64), 'control_indices':np.array([2,3],dtype=np.int64)}
        bindings = {k:'a'*64 for k in probe.FEATURE_BINDINGS}
        bindings['token_coordinates'] = probe.array_digest(arrays['coordinates'])
        metadata = {'schema':'MUI_RESEARCH_FEATURES_V1', 'result_kind':probe.FEATURE_KIND,
            'type_status':'unknown','coverage_contract':probe.SUPPORT_CONTRACT,'bindings':bindings,
            'usable_for_training':False,'data_role':'SEALED_VS_TEST_TECHNICAL_ARTIFACT_NOT_TRAIN_OR_TUNE',
            'arrays_sha256':{k:probe.array_digest(v) for k,v in arrays.items()}}
        return arrays, metadata, bindings

    def test_research_feature_safe_roundtrip_and_exclusive_output(self):
        arrays, _, bindings = self.feature_fixture()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'features.npz'
            receipt = probe.save_research_features(path, arrays['features'], arrays['coordinates'],
                arrays['lesion_indices'], arrays['control_indices'], bindings)
            loaded, meta = probe.load_research_features(path, bindings, expected_file_sha=receipt['file_sha256'])
            self.assertEqual(receipt['file_sha256'], probe.digest(path))
            self.assertTrue(receipt['safe_roundtrip_bit_identical'])
            self.assertEqual(meta['result_kind'], probe.FEATURE_KIND)
            for key in arrays: self.assertEqual(loaded[key].tobytes(), arrays[key].tobytes())
            with self.assertRaisesRegex(probe.ProbeRejected,'output_exists'):
                probe.save_research_features(path, **dict(features=arrays['features'],coordinates=arrays['coordinates'],
                    lesion=arrays['lesion_indices'],control=arrays['control_indices'],bindings=bindings))
            with self.assertRaisesRegex(probe.ProbeRejected,'bindings'):
                probe.load_research_features(path, dict(bindings,candidate='b'*64), expected_file_sha=receipt['file_sha256'])
            with path.open('ab') as f: f.write(b'changed')
            with self.assertRaisesRegex(probe.ProbeRejected,'file_sha_mismatch'):
                probe.load_research_features(path,bindings,expected_file_sha=receipt['file_sha256'])

    def test_research_feature_bad_arrays_and_identity_rejected(self):
        arrays, metadata, bindings = self.feature_fixture()
        for bad in ('missing_binding','candidate_identity','shape','dtype','nonfinite','out_of_range','overlap','tamper','coords','sealed_training'):
            a, m = copy.deepcopy(arrays), copy.deepcopy(metadata)
            if bad == 'missing_binding': del m['bindings']['candidate']
            elif bad == 'candidate_identity': m['result_kind'] = 'LESION_CANDIDATE_MASK'
            elif bad == 'shape': a['features'] = a['features'][:,:767]
            elif bad == 'dtype': a['features'] = a['features'].astype(np.float64)
            elif bad == 'nonfinite': a['features'][0,0] = np.nan
            elif bad == 'out_of_range': a['lesion_indices'][0] = 4
            elif bad == 'overlap': a['control_indices'][0] = 0
            elif bad == 'tamper': a['features'][0,0] += 1
            elif bad == 'sealed_training': m['usable_for_training'] = True
            else: a['coordinates'][1] = a['coordinates'][0]
            with self.subTest(bad=bad), self.assertRaises(probe.ProbeRejected):
                probe.validate_feature_arrays(a,m,bindings)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'bad.npz'
            with path.open('wb') as f:
                np.savez(f, mask=np.zeros((2,2,2),np.uint8),metadata_json=np.array([1],np.uint8))
            with self.assertRaisesRegex(probe.ProbeRejected,'archive_members'):
                probe.load_research_features(path,bindings,expected_file_sha=probe.digest(path))



    def test_loader_snapshot_excludes_before_and_after_capture_replacements(self):
        import io
        arrays, _, bindings = self.feature_fixture()
        with tempfile.TemporaryDirectory() as tmp:
            target, other = Path(tmp)/'target.npz', Path(tmp)/'other.npz'
            receipt = probe.save_research_features(target, arrays['features'], arrays['coordinates'],
                arrays['lesion_indices'], arrays['control_indices'], bindings)
            probe.save_research_features(other, arrays['features']+1, arrays['coordinates'],
                arrays['lesion_indices'], arrays['control_indices'], bindings)
            original, replacement = target.read_bytes(), other.read_bytes()
            real_open = Path.open
            opens = []
            def before(path, *args, **kwargs):
                if path == target and args == ('rb',):
                    opens.append(path)
                    # File is replaced immediately before the snapshot open.
                    target.write_bytes(replacement)
                return real_open(path, *args, **kwargs)
            with patch.object(Path, 'open', before), self.assertRaisesRegex(probe.ProbeRejected,'file_sha_mismatch'):
                probe.load_research_features(target, bindings, expected_file_sha=receipt['file_sha256'])
            self.assertEqual(len(opens),1)
            target.write_bytes(original); opens.clear()
            class ReplaceAfterRead(io.BytesIO):
                def read(self, size=-1):
                    captured = super().read(size)
                    target.write_bytes(replacement)
                    return captured
            def after(path, *args, **kwargs):
                if path == target and args == ('rb',):
                    opens.append(path)
                    return ReplaceAfterRead(original)
                return real_open(path, *args, **kwargs)
            with patch.object(Path, 'open', after):
                loaded, _ = probe.load_research_features(target,bindings,expected_file_sha=receipt['file_sha256'])
            self.assertEqual(len(opens),1)
            self.assertEqual(loaded['features'].tobytes(), arrays['features'].tobytes())
            self.assertNotEqual(target.read_bytes(), original)
            with self.assertRaisesRegex(probe.ProbeRejected,'file_sha_mismatch'):
                probe.load_research_features(target,bindings,expected_file_sha=receipt['file_sha256'])

    def test_loader_bounded_snapshot_refuses_growth_before_numpy(self):
        import io
        arrays, _, bindings = self.feature_fixture()
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)/'features.npz'
            receipt = probe.save_research_features(target, arrays['features'], arrays['coordinates'],
                arrays['lesion_indices'], arrays['control_indices'], bindings)
            original = target.read_bytes()
            sizes = []
            class GrowingStream(io.BytesIO):
                def read(self,size=-1):
                    sizes.append(size)
                    return super().read(size)
            real_open = Path.open
            def growing(path,*args,**kwargs):
                if path == target and args == ('rb',):
                    return GrowingStream(original+b'x'*(8*1024**2))
                return real_open(path,*args,**kwargs)
            with patch.object(Path,'open',growing), patch.object(np,'load') as numpy_load:
                with self.assertRaisesRegex(probe.ProbeRejected,'file_size'):
                    probe.load_research_features(target,bindings,expected_file_sha=receipt['file_sha256'])
                numpy_load.assert_not_called()
            self.assertEqual(sizes,[8*1024**2+1])



if __name__ == '__main__':
    unittest.main()
