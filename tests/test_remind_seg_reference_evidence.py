"""Header-only SEG geometry and source counterexamples; no clinical assertions."""
import copy
import tempfile
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch

import numpy as np
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence
from pydicom.uid import SegmentationStorage
from test_remind_mr_grid_evidence import fixture

from experiments import remind_mr_grid_evidence as grid
from experiments import remind_seg_reference_evidence as audit


def sample(explicit=True):
    mr, mi = fixture()
    seg = Dataset()
    for name in ('PatientID', 'StudyInstanceUID', 'FrameOfReferenceUID'):
        setattr(seg, name, getattr(mr[0], name))
    seg.SeriesInstanceUID = '1.2.8'
    seg.SOPInstanceUID = '1.2.8.1'
    seg.Modality = 'SEG'
    seg.SOPClassUID = SegmentationStorage
    seg.Rows = 2; seg.Columns = 3; seg.NumberOfFrames = 3
    seg.SegmentationType = 'BINARY'
    item = {'image_count': 1, 'study_instance_uid': '1.2.1', 'series_instance_uid': '1.2.8', 'modality': 'SEG'}
    number = Dataset(); number.SegmentNumber = 1
    seg.SegmentSequence = Sequence([number])
    shared = Dataset()
    ori = Dataset(); ori.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
    shared.PlaneOrientationSequence = Sequence([ori])
    measure = Dataset(); measure.PixelSpacing = [1, 1]; measure.SpacingBetweenSlices = 1
    shared.PixelMeasuresSequence = Sequence([measure])
    seg.SharedFunctionalGroupsSequence = Sequence([shared])
    frames = []
    for z in (1, 2, 3):
        frame = Dataset()
        position = Dataset(); position.ImagePositionPatient = [1, 1, z]
        frame.PlanePositionSequence = Sequence([position])
        sid = Dataset(); sid.ReferencedSegmentNumber = 1
        frame.SegmentIdentificationSequence = Sequence([sid])
        if explicit:
            source = Dataset(); source.ReferencedSOPInstanceUID = mr[z].SOPInstanceUID
            frame.SourceImageSequence = Sequence([source])
        frames.append(frame)
    seg.PerFrameFunctionalGroupsSequence = Sequence(frames)
    if explicit:
        ref = Dataset(); ref.SeriesInstanceUID = mr[0].SeriesInstanceUID
        seg.ReferencedSeriesSequence = Sequence([ref])
    return seg, mr, item, grid.grid_card(mr, 'synthetic', mi)


class SegHeaderEvidenceTests(TestCase):
    def run_card(self, args):
        seg, mr, item, card = args
        with patch.object(Dataset, 'pixel_array', new=property(lambda _: self.fail('pixel decoding'))):
            return audit.seg_evidence(seg, mr, 'synthetic', item, card)

    def test_compatible_but_never_formally_paired(self):
        for explicit in (True, False):
            result = self.run_card(sample(explicit))
            self.assertEqual(result['geometry_status'], 'GEOMETRICALLY_COMPATIBLE_ONLY')
            self.assertEqual(result['pairing_status'], 'UNVERIFIED')
            self.assertEqual(result['frame_status_counts'], {'MAPPED': 3})
            self.assertFalse(result['runnable'])
            self.assertNotIn('1.2.1', str(result))

    def test_same_shape_identity_and_explicit_sources(self):
        for mode in ('patient', 'study', 'for', 'series', 'missing_sop', 'source_series', 'source_self_series', 'source_sop'):
            with self.subTest(mode=mode):
                args = sample(); seg = args[0]
                names = {'patient': 'PatientID', 'study': 'StudyInstanceUID',
                         'for': 'FrameOfReferenceUID', 'series': 'SeriesInstanceUID'}
                if mode in names:
                    setattr(seg, names[mode], 'other' if mode == 'patient' else '1.9')
                elif mode == 'missing_sop':
                    del seg.SOPInstanceUID
                elif mode in ('source_series', 'source_self_series'):
                    seg.ReferencedSeriesSequence[0].SeriesInstanceUID = ('1.9' if mode == 'source_series'
                                                                       else seg.SeriesInstanceUID)
                else:
                    seg.PerFrameFunctionalGroupsSequence[0].SourceImageSequence[0].ReferencedSOPInstanceUID = '1.9'
                result = self.run_card(args)
                self.assertEqual(result['pairing_status'], 'REJECTED')
                self.assertEqual(result['geometry_status'], 'REJECTED')
                self.assertTrue(all(f['status'] == 'NOT_RUN' for f in result['frames']))

    def test_declared_frame_count_and_segment_identity(self):
        for mode in ('missing_first', 'missing_last', 'frame_count', 'segment', 'missing_macro'):
            args = sample(); seg = args[0]
            if mode == 'missing_first':
                del seg.PerFrameFunctionalGroupsSequence[0]
            elif mode == 'missing_last':
                del seg.PerFrameFunctionalGroupsSequence[-1]
            elif mode == 'frame_count':
                seg.NumberOfFrames = 4
            elif mode == 'segment':
                seg.PerFrameFunctionalGroupsSequence[1].SegmentIdentificationSequence[0].ReferencedSegmentNumber = 2
            else:
                del seg.PerFrameFunctionalGroupsSequence[0].PlanePositionSequence
            self.assertEqual(self.run_card(args)['geometry_status'], 'REJECTED')

    def test_same_shape_bad_geometry(self):
        for mode in ('duplicate', 'overlap', 'direction', 'spacing', 'drift', 'outside', 'nonfinite'):
            with self.subTest(mode=mode):
                args = sample(); seg = args[0]
                shared = seg.SharedFunctionalGroupsSequence[0]
                if mode == 'duplicate':
                    seg.PerFrameFunctionalGroupsSequence[-1] = copy.deepcopy(seg.PerFrameFunctionalGroupsSequence[0])
                elif mode == 'overlap':
                    seg.PerFrameFunctionalGroupsSequence[-1].PlanePositionSequence[0].ImagePositionPatient = [2, 1, 1]
                elif mode == 'direction':
                    shared.PlaneOrientationSequence[0].ImageOrientationPatient = [0, 1, 0, -1, 0, 0]
                elif mode == 'spacing':
                    shared.PixelMeasuresSequence[0].PixelSpacing = [1, 1.001]
                elif mode == 'drift':
                    for i, f in enumerate(seg.PerFrameFunctionalGroupsSequence):
                        f.PlanePositionSequence[0].ImagePositionPatient[0] += i*.0006
                elif mode == 'outside':
                    seg.PerFrameFunctionalGroupsSequence[1].PlanePositionSequence[0].ImagePositionPatient[0] = -1
                else:
                    shared.PixelMeasuresSequence[0].PixelSpacing = [float('nan'), 1]
                result = self.run_card(args)
                self.assertEqual(result['geometry_status'], 'REJECTED')
                self.assertIn('REJECTED', result['frame_status_counts'])

    def test_outer_corners_and_ambiguous_planes(self):
        args = sample(); seg, mr = args[:2]
        for d in mr:
            d.Rows = 200; d.Columns = 200
        seg.Rows = 100; seg.Columns = 100
        theta = .00003
        seg.SharedFunctionalGroupsSequence[0].PlaneOrientationSequence[0].ImageOrientationPatient = [
            np.cos(theta), np.sin(theta), 0, -np.sin(theta), np.cos(theta), 0]
        result = self.run_card(args)
        self.assertEqual(result['geometry_status'], 'REJECTED')
        self.assertGreater(result['frames'][0]['max_corner_error_mm'], .001)
        args = sample()
        args[1].append(copy.deepcopy(args[1][1]))
        self.assertEqual(self.run_card(args)['geometry_status'], 'REJECTED')

    def test_declared_pitch_conflict_and_partial_metadata(self):
        for mode in ('all_conflict', 'one_conflict', 'one_missing', 'all_missing', 'single_frame', 'gap'):
            with self.subTest(mode=mode):
                args = sample(False); seg = args[0]
                shared = seg.SharedFunctionalGroupsSequence[0]
                if mode == 'all_conflict':
                    shared.PixelMeasuresSequence[0].SpacingBetweenSlices = 2
                elif mode in ('one_conflict', 'one_missing'):
                    measures = copy.deepcopy(shared.PixelMeasuresSequence)
                    del shared.PixelMeasuresSequence
                    for frame in seg.PerFrameFunctionalGroupsSequence:
                        frame.PixelMeasuresSequence = copy.deepcopy(measures)
                    target = seg.PerFrameFunctionalGroupsSequence[-1].PixelMeasuresSequence[0]
                    if mode == 'one_conflict':
                        target.SpacingBetweenSlices = 2
                    else:
                        del target.SpacingBetweenSlices
                elif mode == 'all_missing':
                    del shared.PixelMeasuresSequence[0].SpacingBetweenSlices
                elif mode == 'single_frame':
                    seg.PerFrameFunctionalGroupsSequence = Sequence([seg.PerFrameFunctionalGroupsSequence[0]])
                    seg.NumberOfFrames = 1
                else:
                    seg.PerFrameFunctionalGroupsSequence[-1].PlanePositionSequence[0].ImagePositionPatient[2] = 4
                result = self.run_card(args)
                self.assertEqual(result['geometry_status'], 'REJECTED')
                self.assertTrue(result['failures'])

    def test_missing_plane_retains_quantitative_failure(self):
        args = sample(False)
        args[0].PerFrameFunctionalGroupsSequence[0].PlanePositionSequence[0].ImagePositionPatient[2] += .2
        result = self.run_card(args)
        frame = result['frames'][0]
        self.assertEqual(frame['candidate_count'], 0)
        self.assertAlmostEqual(frame['off_plane_error_mm'], .2)
        self.assertIsNone(frame['max_corner_error_mm'])
        self.assertEqual(frame['corner_status'], 'NOT_RUN_NO_UNIQUE_PLANE')

    def test_frame_source_within_case_must_match_mapped_slice(self):
        args = sample()
        seg, mr = args[:2]
        seg.PerFrameFunctionalGroupsSequence[0].SourceImageSequence[0].ReferencedSOPInstanceUID = mr[3].SOPInstanceUID
        result = self.run_card(args)
        self.assertEqual(result['pairing_status'], 'REJECTED')
        self.assertEqual(result['geometry_status'], 'REJECTED')

    def test_rejected_mr_is_never_upgraded(self):
        args = sample(False)
        args[3]['status'] = 'REJECTED'; args[3]['bounded_geometry'] = False
        result = self.run_card(args)
        self.assertEqual(result['geometry_status'], 'GEOMETRICALLY_COMPATIBLE_ONLY')
        self.assertEqual(result['mr_input_status'], 'REJECTED')
        self.assertFalse(result['mr_input_upgraded'])
        self.assertFalse(result['runnable'])

    def test_cli_refuses_overwrite_before_source_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'existing.json'
            out.write_text('original')
            with patch('sys.argv', ['audit', '--output', str(out)]), \
                 patch.object(audit, 'build_report', side_effect=AssertionError('source read')):
                with self.assertRaisesRegex(ValueError, 'output_exists'):
                    audit.main()
            self.assertEqual(out.read_text(), 'original')

    def test_sequence_description_and_contrast_stay_unknown(self):
        for desc in ('3D_AX_T1_postcontrast', 'T1+C'):
            _, mr, _, _ = sample()
            for d in mr:
                d.SeriesDescription = desc; d.ContrastBolusAgent = 'Gadolinium'
            result = audit.sequence_card(mr, {'series_description': desc})
            self.assertEqual(result['state'], 'UNKNOWN')
            self.assertTrue(result['description_matches_frozen_manifest'])
            self.assertFalse(result['model_qualification_called'])


if __name__ == '__main__':
    main()
