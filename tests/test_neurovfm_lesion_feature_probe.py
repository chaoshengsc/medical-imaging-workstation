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


if __name__ == '__main__':
    unittest.main()
