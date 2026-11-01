"""Same-shape counterexamples for header-only evidence, independent of model assets."""
import copy
import csv
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import pydicom
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.sequence import Sequence
from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage, SegmentationStorage

from experiments import remind_mr_grid_evidence as evidence


def fixture():
    headers = []
    for i in range(5):
        d = Dataset()
        d.PatientID = 'synthetic'
        d.StudyInstanceUID = '1.2.1'
        d.SeriesInstanceUID = '1.2.2'
        d.FrameOfReferenceUID = '1.2.3'
        d.SOPInstanceUID = f'1.2.4.{i+1}'
        d.SOPClassUID = MRImageStorage
        d.Modality = 'MR'
        d.Rows = 5
        d.Columns = 7
        d.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
        d.ImagePositionPatient = [0, 0, i]
        d.PixelSpacing = [1, 1]
        d.SpacingBetweenSlices = 1
        d.SliceThickness = 1
        headers.append(d)
    item = {'image_count': 5, 'study_instance_uid': '1.2.1',
            'series_instance_uid': '1.2.2', 'modality': 'MR'}
    return headers, item


class TestHeaderEvidence(unittest.TestCase):
    def test_consistent_grid_and_shuffle(self):
        h, item = fixture()
        for stack in (h, list(reversed(h))):
            with patch.object(Dataset, 'pixel_array', new=property(lambda _: self.fail('pixel decode'))):
                card = evidence.grid_card(stack, 'synthetic', item)
            self.assertEqual(card['status'], 'HEADER_GEOMETRY_ONLY')
            self.assertTrue(card['product_full_grid'])
            self.assertTrue(card['bounded_geometry'])
            self.assertNotIn('1.2.1', str(card))

    def test_same_shape_identity(self):
        for name in ('PatientID', 'StudyInstanceUID', 'SeriesInstanceUID', 'FrameOfReferenceUID'):
            with self.subTest(name=name):
                h, item = fixture()
                setattr(h[2], name, 'different' if name == 'PatientID' else '1.9')
                card = evidence.grid_card(h, 'synthetic', item)
                self.assertEqual(card['status'], 'REJECTED')
                self.assertIsNone(card['identity'])
                self.assertFalse(card['bounded_geometry'])

    def test_missing_for_and_duplicate_sop(self):
        for name in ('missing_for', 'duplicate_sop'):
            h, item = fixture()
            if name == 'missing_for':
                del h[2].FrameOfReferenceUID
            else:
                h[2].SOPInstanceUID = h[0].SOPInstanceUID
            self.assertEqual(evidence.grid_card(h, 'synthetic', item)['status'], 'REJECTED')

    def test_endpoint_and_middle_missing(self):
        h, item = fixture()
        for index in (0, 2, 4):
            bad = h[:index] + h[index+1:]
            card = evidence.grid_card(bad, 'synthetic', item)
            self.assertEqual(card['failures'], ['dicom_count_mismatch'])
            self.assertEqual(card['status'], 'REJECTED')

    def test_conflict_irregular_pitch_and_drift(self):
        for mode in ('conflict', '022', 'drift', 'corners', 'mixed_matrix', 'multiframe'):
            with self.subTest(mode=mode):
                h, item = fixture()
                if mode == 'conflict':
                    for d in h:
                        d.SpacingBetweenSlices = 2
                elif mode == '022':
                    h[-1].ImagePositionPatient[2] += 0.0013
                elif mode == 'drift':
                    for i, d in enumerate(h):
                        d.ImagePositionPatient[0] = 0.0006*i
                elif mode == 'corners':
                    h[2].PixelSpacing = [1.0009, 1]
                elif mode == 'mixed_matrix':
                    h[2].Rows = 6
                else:
                    h[2].NumberOfFrames = 2
                card = evidence.grid_card(h, 'synthetic', item)
                self.assertEqual(card['status'], 'REJECTED')
                self.assertTrue(card['failures'])

    def test_seg_independent_missing_and_wrong_sources(self):
        mr, _ = fixture()
        seg = copy.deepcopy(mr[0])
        seg.Modality = 'SEG'
        seg.SeriesInstanceUID = '1.2.8'
        seg.SOPClassUID = SegmentationStorage
        item = {'image_count': 1, 'study_instance_uid': '1.2.1',
                'series_instance_uid': '1.2.8', 'modality': 'SEG'}
        result = evidence.seg_card([seg], 'synthetic', item, mr)
        self.assertEqual(result['pairing_status'], 'UNVERIFIED')
        self.assertEqual(result['reference_state'], 'MISSING_EXPLICIT_SOURCE_REFERENCES')
        for mode in ('patient', 'for', 'series', 'sop'):
            ds = copy.deepcopy(seg)
            if mode == 'patient':
                ds.PatientID = 'other'
            elif mode == 'for':
                ds.FrameOfReferenceUID = '1.9'
            else:
                ref = Dataset()
                if mode == 'series':
                    ref.SeriesInstanceUID = '1.9'
                    ds.ReferencedSeriesSequence = Sequence([ref])
                else:
                    ref.ReferencedSOPInstanceUID = '1.9'
                    ds.SourceImageSequence = Sequence([ref])
            self.assertEqual(evidence.seg_card([ds], 'synthetic', item, mr)['pairing_status'], 'REJECTED')

    def archive(self, folder, *, csv_mode=None):
        headers, item = fixture()
        members = {}
        for i, ds in enumerate(headers):
            ds.file_meta = FileMetaDataset()
            ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
            ds.BitsAllocated = 16
            ds.PixelData = b'\0'*70  # Deliberately present; header reader must stop before it.
            stream = io.BytesIO()
            pydicom.dcmwrite(stream, ds, enforce_file_format=True)
            members[f'{i}.dcm'] = stream.getvalue()
        text = io.StringIO()
        writer = csv.writer(text); writer.writerow(['Filename', 'MD5Hash'])
        for i in range(5):
            writer.writerow([f'{0 if csv_mode == "duplicate" else i}.dcm',
                             'invalid' if csv_mode == 'md5' else 'a'*32])
        item['official_uncompressed_bytes'] = sum(map(len, members.values()))
        members['files.csv'] = text.getvalue().encode()
        path = folder/'test.zip'
        with zipfile.ZipFile(path, 'w') as z:
            for name, data in members.items():
                z.writestr(name, data)
        ledger = {'status': 'complete', 'zip_bytes': path.stat().st_size,
                  'sha256': evidence.digest_file(path), 'dicom_count': 5,
                  'uncompressed_bytes': sum(map(len, members.values()))}
        return path, item, ledger

    def test_archive_headers_never_decode_pixels(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, item, ledger = self.archive(Path(tmp))
            with patch.object(Dataset, 'pixel_array', new=property(lambda _: self.fail('pixel decode'))):
                headers, receipt = evidence.archive_headers(path, item, ledger)
            self.assertEqual(len(headers), 5)
            self.assertTrue(all('PixelData' not in d for d in headers))
            self.assertTrue(receipt['per_member_md5_unverified'])
            self.assertGreater(receipt['all_member_bytes'], receipt['dicom_bytes'])

    def test_archive_bad_ledgers_and_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            for field in ('sha256', 'zip_bytes', 'dicom_count', 'uncompressed_bytes', 'status'):
                path, item, ledger = self.archive(Path(tmp))
                ledger[field] = 'bad' if isinstance(ledger[field], str) else ledger[field]+1
                with self.assertRaises(ValueError, msg=field):
                    evidence.archive_headers(path, item, ledger)
            path, item, ledger = self.archive(Path(tmp))
            item['official_uncompressed_bytes'] += 1
            with self.assertRaisesRegex(ValueError, 'dicom_bytes_mismatch'):
                evidence.archive_headers(path, item, ledger)
            for mode in ('duplicate', 'md5'):
                path, item, ledger = self.archive(Path(tmp), csv_mode=mode)
                with self.assertRaises(ValueError):
                    evidence.archive_headers(path, item, ledger)

    def test_directory_members_rejected_before_content_read(self):
        for name in ('../escape/', '/absolute/', 'safe-directory/'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                path, item, ledger = self.archive(Path(tmp))
                with zipfile.ZipFile(path, 'a') as archive:
                    archive.writestr(name, b'')
                ledger['zip_bytes'] = path.stat().st_size
                ledger['sha256'] = evidence.digest_file(path)
                with patch.object(zipfile.ZipFile, 'open', side_effect=AssertionError('member read')):
                    with self.assertRaisesRegex(ValueError, 'zip_directory_rejected'):
                        evidence.archive_headers(path, item, ledger)

    def test_pinned_metadata_tamper_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            name = next(iter(evidence.PINS))
            path = root/name
            path.parent.mkdir(parents=True)
            path.write_text('{}')
            with self.assertRaisesRegex(ValueError, 'pinned_metadata_mismatch'):
                evidence.build_report(root)


if __name__ == '__main__':
    unittest.main()
