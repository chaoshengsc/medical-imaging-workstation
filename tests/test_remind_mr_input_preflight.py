"""Fixed-cohort safety and real adapter controls using synthetic MR only."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from test_remind_mr_grid_evidence import fixture
from test_vs_seg_t1_adapter import _orientations, _series

from experiments import remind_mr_input_preflight as pre
from vs_seg_t1_research_adapter import ResearchInputRejected


class MRInputPreflightTests(unittest.TestCase):
    def test_forbidden_cases_never_validate(self):
        for case in ('ReMIND-002', 'ReMIND-008', 'ReMIND-010', 'ReMIND-022'):
            with patch.object(pre, 'frozen_inputs', side_effect=AssertionError('read')):
                with self.assertRaisesRegex(ValueError, 'case_not_authorized'):
                    pre.validated_case(Path('.'), case)

    def test_validated_case_rejects_same_shape_wrong_identity_and_zip(self):
        h, item = fixture()
        for d in h:
            d.PatientID = pre.ELIGIBLE[0]
        good = pre.evidence.grid_card(h, pre.ELIGIBLE[0], item)
        receipt = {'zip_sha256': 'a'*64}
        card = {'case': pre.ELIGIBLE[0], 'mr': good, 'runnable': False,
                'archives': {'MR': receipt}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            base = root/'Annotation_Projects/remind-glioma-batch15'
            base.mkdir(parents=True)
            (base/'manifest.json').write_text(pre.json.dumps({'cases': [
                {'patient_id': pre.ELIGIBLE[0], 'series': [item]}]}))
            (base/'transfer_ledger.json').write_text(pre.json.dumps({'series': {'1.2.2': {}}}))
            with patch.object(pre, 'frozen_inputs', return_value={'cards': [card]}), \
                 patch.object(pre.evidence, 'local_file', return_value=root/'mr.zip'):
                with patch.object(pre.evidence, 'archive_headers', return_value=(h, receipt)):
                    pre.validated_case(root, pre.ELIGIBLE[0])
                for field in ('PatientID', 'FrameOfReferenceUID'):
                    bad = copy.deepcopy(h)
                    setattr(bad[2], field, 'other' if field == 'PatientID' else '1.9')
                    with patch.object(pre.evidence, 'archive_headers', return_value=(bad, receipt)):
                        with self.assertRaisesRegex(ValueError, 'header_identity_or_geometry_mismatch'):
                            pre.validated_case(root, pre.ELIGIBLE[0])
                with patch.object(pre.evidence, 'archive_headers', side_effect=ValueError('zip_sha256_mismatch')):
                    with self.assertRaisesRegex(ValueError, 'zip_sha256_mismatch'):
                        pre.validated_case(root, pre.ELIGIBLE[0])

    def test_real_adapter_good_and_bad_intensity(self):
        sv = _series(_orientations()['oblique'])
        frames = copy.deepcopy(sv.datasets)
        normal = np.cross(frames[0].ImageOrientationPatient[:3], frames[0].ImageOrientationPatient[3:])
        frames[-1].ImagePositionPatient = np.asarray(frames[-1].ImagePositionPatient) + normal*.0001
        baseline = copy.deepcopy(frames)
        # Stand-in file hashing only; real SeriesVolume + rescale + normalization + restore.
        with patch('vs_seg_t1_research_adapter.pydicom.dcmread', side_effect=frames), \
             patch('vs_seg_t1_research_adapter._sha256_of_file', return_value='a'*64):
            result = pre.prepare_pixels([Path(f'{i}.dcm') for i in range(len(frames))])
        self.assertTrue(result['actual_restore_bit_identical'])
        self.assertAlmostEqual(result['normalized_std'], 1, places=5)
        self.assertEqual(result['source_shape'], [5, 7, 9])
        self.assertEqual(len(result['source_array_sha256']), 64)
        for mode in ('rescale', 'nan_rescale', 'constant'):
            frames = copy.deepcopy(baseline)
            if mode == 'constant':
                for d in frames:
                    d.pixel_array = np.full((7, 9), 5, dtype=np.int16)
            else:
                frames[-1].RescaleSlope = 2 if mode == 'rescale' else float('nan')
            with patch('vs_seg_t1_research_adapter.pydicom.dcmread', side_effect=frames):
                with self.assertRaises(ResearchInputRejected):
                    pre.prepare_pixels([Path(f'{i}.dcm') for i in range(len(frames))])

    def test_monitor_parses_whole_group(self):
        result = Mock(stdout='9 10\n12 20\n9 30\n')
        with patch.object(pre.subprocess, 'run', return_value=result):
            self.assertEqual(pre.group_rss(9), 40*1024)
            self.assertIsNone(pre.group_rss(99))
        with patch.object(pre.subprocess, 'run', return_value=Mock(stdout='9 invalid')):
            with self.assertRaises(ValueError):
                pre.group_rss(9)

    def test_monitor_permission_stops_before_launch(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(pre, 'group_rss', side_effect=PermissionError), \
             patch.object(pre.subprocess, 'Popen') as launch:
            outcome = pre.supervise(['unused'], Path(tmp))
        self.assertEqual(outcome['status'], 'STOP_MONITOR')
        self.assertTrue(outcome['cleanup_confirmed'])
        launch.assert_not_called()

    def test_timeout_rss_monitor_and_cleanup_failures(self):
        for mode, expected in [('timeout', 'STOP_TIMEOUT'), ('rss', 'STOP_RSS'),
                               ('monitor', 'STOP_MONITOR'), ('cleanup', 'STOP_CLEANUP')]:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                proc = Mock(pid=123, returncode=None)
                proc.poll.return_value = None
                samples = [10, PermissionError()] if mode == 'monitor' else [10, 100]
                with patch.object(pre.subprocess, 'Popen', return_value=proc), \
                     patch.object(pre, 'group_rss', side_effect=samples), \
                     patch.object(pre, 'stop_group', return_value=mode != 'cleanup') as stop:
                    outcome = pre.supervise(['unused'], Path(tmp),
                                            timeout=0 if mode == 'timeout' else 120, rss_limit=50)
                self.assertEqual(outcome['status'], expected)
                self.assertEqual(stop.call_count, 1)

    def test_cleanup_confirms_descendants_not_only_leader(self):
        proc = Mock(pid=123)
        proc.poll.return_value = 0
        with patch.object(pre, 'group_alive', side_effect=[True, False]), \
             patch.object(pre.os, 'killpg') as kill:
            self.assertTrue(pre.stop_group(proc))
            kill.assert_called_once()

    def test_batch_stop_and_failed_input_continuation(self):
        for mode in ('input', 'monitor', 'cleanup'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                output = root / 'result.json'
                count = []
                def supervise(command, work, count=count, mode=mode):
                    case = command[command.index('--child')+1]
                    count.append(case)
                    status = 'COMPLETED' if mode == 'input' else 'STOP_MONITOR'
                    if status == 'COMPLETED':
                        (work/'result.json').write_text(pre.json.dumps({'case': case, 'status': 'FAILED_INPUT'}))
                    return {'status': status, 'cleanup_confirmed': True}
                with patch.object(pre, 'frozen_inputs', return_value={}), \
                     patch.object(pre.evidence, 'build_report', return_value={}), \
                     patch.object(pre, 'supervise', side_effect=supervise), \
                     patch.object(pre.shutil, 'rmtree', side_effect=OSError if mode == 'cleanup' else None):
                    report = pre.run_batch(root, output)
                self.assertEqual(report['summary']['denominator'], 15)
                if mode == 'input':
                    self.assertEqual(tuple(count), pre.ELIGIBLE)
                    self.assertEqual(report['summary']['status_counts']['FAILED_INPUT'], 11)
                else:
                    self.assertEqual(count, [pre.ELIGIBLE[0]])
                    self.assertEqual(report['summary']['status_counts']['NOT_RUN_AFTER_STOP'], 10)
                    self.assertIsNotNone(report['stop_reason'])
                with self.assertRaisesRegex(ValueError, 'output_exists'):
                    pre.run_batch(root, output)


if __name__ == '__main__':
    unittest.main()
