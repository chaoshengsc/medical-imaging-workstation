"""旧工程身份字段的保存、重连和冲突回归，仅使用合成 DICOM。"""
import copy
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import numpy as np
from pydicom.uid import generate_uid
from test_gui import _rewrite_project, _write_min_dcm

from project_store import capture_project_snapshot, load_project_snapshot, save_project_snapshot
from study_data import SeriesRecord, StudyDocument, read_series_directory


class LegacyProjectIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.study = generate_uid()
        self.a = self.source('a')
        self.b = self.source('b')
        self.path = self.root / 'legacy.miwproj'
        doc = StudyDocument(self.study)
        doc.attach_sources([self.a, self.b])
        doc.edit_mask(self.b.series_uid, [2, 3], 7, layer_id='working-manual')
        save_project_snapshot(capture_project_snapshot(doc), self.path)

    def source(self, name, patient='PAT_A', issuer='HOSP_A'):
        directory = self.root / name
        directory.mkdir()
        uid = generate_uid()
        for z in range(3):
            _write_min_dcm(str(directory / f'{z}.dcm'), (8, 8), uid, float(z), z + 1,
                           pid=patient, issuer=issuer, study_uid=self.study)
        return read_series_directory(str(directory)).series[0]

    def legacy(self, *fields):
        def strip(manifest, members):
            for row in manifest['series']:
                for field in fields:
                    row.pop(field, None)
        _rewrite_project(self.path, strip)
        return load_project_snapshot(self.path)

    def assert_atomic_rejection(self, doc, sources):
        before = (doc.patient_id, doc.patient_issuer, doc.revision,
                  [(key, row.source, row.patient_id, row.patient_issuer)
                   for key, row in doc.series.items()])
        with self.assertRaises(ValueError):
            doc.attach_sources(sources)
        after = (doc.patient_id, doc.patient_issuer, doc.revision,
                 [(key, row.source, row.patient_id, row.patient_issuer)
                  for key, row in doc.series.items()])
        self.assertEqual(before, after)

    def test_partial_reconnect_preserves_offline_annotations(self):
        doc = self.legacy('patient_id', 'patient_issuer')
        expected = doc.series[self.b.series_uid].layers['working-manual'].mask.copy()
        doc.attach_sources([self.a])
        doc.edit_mask(self.a.series_uid, [5], 9, layer_id='working-manual')
        save_project_snapshot(capture_project_snapshot(doc), self.path)
        reopened = load_project_snapshot(self.path)
        self.assertIsNone(reopened.series[self.b.series_uid].patient_id)
        np.testing.assert_array_equal(reopened.series[self.b.series_uid].layers['working-manual'].mask, expected)
        reopened.attach_sources([self.b])
        self.assertEqual(reopened.series[self.a.series_uid].layers['working-manual'].mask.flat[5], 9)
        save_project_snapshot(capture_project_snapshot(reopened), self.path)
        final = load_project_snapshot(self.path)
        np.testing.assert_array_equal(final.series[self.b.series_uid].layers['working-manual'].mask, expected)
        final.attach_sources([self.a])
        final.undo()
        self.assertEqual(final.series[self.a.series_uid].layers['working-manual'].mask.flat[5], 0)

    def test_legacy_offline_roundtrip(self):
        doc = self.legacy('patient_id', 'patient_issuer')
        save_project_snapshot(capture_project_snapshot(doc), self.path)
        reopened = load_project_snapshot(self.path)
        self.assertEqual(len(reopened.series), 2)
        self.assertTrue(all(row.patient_id is None for row in reopened.series.values()))

    def test_unresolved_offline_series_blocks_new_series(self):
        doc = self.legacy('patient_id', 'patient_issuer')
        extra = self.source('extra')
        self.assert_atomic_rejection(doc, [self.a, extra])
        doc.attach_sources([self.a])
        self.assert_atomic_rejection(doc, [extra])
        self.assert_atomic_rejection(doc, [self.source('other', patient='PAT_B')])
        self.assert_atomic_rejection(doc, [self.source('empty', patient='')])
        doc.attach_sources([self.b])
        doc.attach_sources([extra])
        self.assertEqual(len(doc.series), 3)

    def test_missing_issuer_reconnects_and_persists_unknown(self):
        doc = self.legacy('patient_issuer')
        self.assertIsNone(doc.series[self.a.series_uid].patient_issuer)
        save_project_snapshot(capture_project_snapshot(doc), self.path)
        doc = load_project_snapshot(self.path)
        self.assertIsNone(doc.series[self.a.series_uid].patient_issuer)
        doc.attach_sources([self.a])
        self.assertEqual(doc.series[self.a.series_uid].patient_issuer, 'HOSP_A')
        self.assertIsNone(doc.series[self.b.series_uid].patient_issuer)
        save_project_snapshot(capture_project_snapshot(doc), self.path)
        doc = load_project_snapshot(self.path)
        doc.attach_sources([self.b])
        self.assertEqual(doc.patient_identity, ('PAT_A', 'HOSP_A'))

    def test_missing_issuer_requires_original_source_and_geometry(self):
        doc = self.legacy('patient_issuer')
        self.assert_atomic_rejection(doc, [self.source('new')])
        for field in ('source_binding', 'geometry_binding'):
            changed = copy.deepcopy(getattr(self.a, field))
            if field == 'source_binding':
                changed['digest'] = 'changed'
            else:
                changed['affine_lps'][0][3] += 1
            candidate = (replace(self.a, source_binding=changed) if field == 'source_binding'
                         else replace(self.a, affine=np.asarray(changed['affine_lps'])))
            self.assert_atomic_rejection(doc, [candidate])
        doc.series[self.a.series_uid].geometry_binding = None
        self.assert_atomic_rejection(doc, [replace(self.a, affine=None)])

    def test_partial_issuer_conflict_is_atomic_after_reopen(self):
        doc = self.legacy('patient_issuer')
        doc.attach_sources([self.a])
        save_project_snapshot(capture_project_snapshot(doc), self.path)
        doc = load_project_snapshot(self.path)
        changed = copy.deepcopy(self.b.datasets)
        for ds in changed:
            ds.IssuerOfPatientID = 'HOSP_B'
        self.assert_atomic_rejection(doc, [replace(self.b, datasets=changed)])
        for ds in changed:
            ds.PatientID = 'PAT_B'
            ds.IssuerOfPatientID = 'HOSP_A'
        self.assert_atomic_rejection(doc, [replace(self.b, datasets=changed)])
        doc.attach_sources([self.b])

    def assert_gui_roundtrip(self, a, b, directory_a, directory_b):
        from PySide6.QtWidgets import QApplication

        import main

        app = QApplication.instance() or QApplication([])
        viewer = main.MedicalViewer(project_dir=str(self.root / 'gui-projects'), autosave=False)
        viewer._kickoff_ai = lambda: None
        try:
            self.assertTrue(viewer.open_project(str(self.path)))
            viewer.load_data(str(self.root / directory_a))
            doc = viewer.study_document
            self.assertIsNone(doc.series[b.series_uid].source)
            expected = doc.series[b.series_uid].layers['working-manual'].mask.copy()
            doc.edit_mask(a.series_uid, [5], 9, layer_id='working-manual')
            self.assertTrue(viewer.save_project(), viewer._last_save_error)
            self.assertTrue(viewer.open_project(str(self.path)))
            viewer.load_data(str(self.root / directory_b))
            self.assertIsNotNone(viewer.study_document.series[b.series_uid].source)
            np.testing.assert_array_equal(
                viewer.study_document.series[b.series_uid].layers['working-manual'].mask, expected)
            self.assertTrue(viewer.save_project(), viewer._last_save_error)
            viewer._undo_mask_edit()
            self.assertEqual(viewer.study_document.series[a.series_uid].layers['working-manual'].mask.flat[5], 0)
            self.assertTrue(viewer.save_project(), viewer._last_save_error)
            restored = load_project_snapshot(self.path)
            np.testing.assert_array_equal(restored.series[b.series_uid].layers['working-manual'].mask, expected)
        finally:
            viewer.close()
            app.processEvents()

    def test_gui_partial_legacy_save_and_reconnect(self):
        self.legacy('patient_id', 'patient_issuer')
        self.assert_gui_roundtrip(self.a, self.b, 'a', 'b')

    def test_gui_missing_dicom_patient_id_save_reopen_and_undo(self):
        a, b = self.empty_patient_legacy('gui')
        self.assert_gui_roundtrip(a, b, 'empty_agui', 'empty_bgui')
        restored = load_project_snapshot(self.path)
        self.assertTrue(all(row.patient_id is None for row in restored.series.values()))

    def empty_patient_legacy(self, suffix):
        import pydicom

        sources = []
        doc = StudyDocument(self.study)
        for name in ('empty_a', 'empty_b'):
            directory = name + suffix
            self.source(directory, patient='', issuer='')
            for path in (self.root / directory).glob('*.dcm'):
                ds = pydicom.dcmread(path)
                for tag in ('PatientID', 'IssuerOfPatientID'):
                    if tag in ds:
                        del ds[tag]
                ds.save_as(path, enforce_file_format=True)
            source = read_series_directory(str(self.root / directory)).series[0]
            sources.append(source)
            record = SeriesRecord.from_source(source)
            # 构造旧包的既有记录，患者字段在旧格式中尚未存在。
            record.patient_id = record.patient_issuer = None
            doc.series[source.series_uid] = record
        doc.edit_mask(sources[1].series_uid, [2, 3], 7, layer_id='working-manual')
        save_project_snapshot(capture_project_snapshot(doc), self.path)
        return sources

    def test_missing_dicom_patient_id_partial_and_full_reconnection_roundtrip(self):
        for together in (False, True):
            with self.subTest(reconnect_together=together):
                a, b = self.empty_patient_legacy(str(together))
                self.assertTrue(all('PatientID' not in ds for src in (a, b) for ds in src.datasets))
                doc = load_project_snapshot(self.path)
                doc.attach_sources([a, b] if together else [a])
                doc.edit_mask(a.series_uid, [5], 9, layer_id='working-manual')
                self.assertIsNone(doc.series[a.series_uid].patient_id)
                expected_b = doc.series[b.series_uid].layers['working-manual'].mask.copy()
                save_project_snapshot(capture_project_snapshot(doc), self.path)
                reopened = load_project_snapshot(self.path)
                self.assertTrue(all(row.patient_id is None for row in reopened.series.values()))
                np.testing.assert_array_equal(reopened.series[b.series_uid].layers['working-manual'].mask, expected_b)
                reopened.attach_sources([a, b])
                reopened.undo()
                self.assertEqual(reopened.series[a.series_uid].layers['working-manual'].mask.flat[5], 0)
                reopened.undo()
                self.assertFalse(reopened.series[b.series_uid].layers['working-manual'].mask.any())
                reopened.edit_mask(b.series_uid, [8], 6, layer_id='working-manual')
                save_project_snapshot(capture_project_snapshot(reopened), self.path)
                final = load_project_snapshot(self.path)
                final.attach_sources([a, b])
                self.assertEqual(final.series[b.series_uid].layers['working-manual'].mask.flat[8], 6)
                final.undo()
                self.assertFalse(final.series[b.series_uid].layers['working-manual'].mask.any())

    def test_missing_dicom_patient_id_rejects_hitchhiking_and_changed_bindings(self):
        a, b = self.empty_patient_legacy('negative')
        doc = load_project_snapshot(self.path)
        extra = self.source('new_empty', patient='', issuer='')
        self.assert_atomic_rejection(doc, [a, extra])
        doc.attach_sources([a])
        self.assert_atomic_rejection(doc, [extra])
        self.assert_atomic_rejection(doc, [self.source('new_named')])
        bad_affine = b.affine.copy()
        bad_affine[0, 3] += 1
        self.assert_atomic_rejection(doc, [replace(b, affine=bad_affine)])
        bad_binding = copy.deepcopy(b.source_binding)
        bad_binding['digest'] = 'changed'
        self.assert_atomic_rejection(doc, [replace(b, source_binding=bad_binding)])
        doc.attach_sources([b])
        self.assert_atomic_rejection(doc, [extra])
        def explicit_empty(manifest, members):
            for row in manifest['series']:
                row['patient_id'] = ''
        _rewrite_project(self.path, explicit_empty)
        from project_store import ProjectError
        with self.assertRaises(ProjectError):
            load_project_snapshot(self.path)
        doc.series[a.series_uid].patient_id = ''
        with self.assertRaises(ProjectError):
            capture_project_snapshot(doc)

    def test_known_issuer_conflict_and_known_empty_are_rejected(self):
        doc = load_project_snapshot(self.path)
        changed = copy.deepcopy(self.a.datasets)
        for ds in changed:
            ds.IssuerOfPatientID = 'HOSP_B'
        self.assert_atomic_rejection(doc, [replace(self.a, datasets=changed)])
        def explicit_empty(manifest, members):
            for row in manifest['series']:
                row['patient_issuer'] = ''
        _rewrite_project(self.path, explicit_empty)
        doc = load_project_snapshot(self.path)
        self.assert_atomic_rejection(doc, [self.a])


if __name__ == '__main__':
    unittest.main()
