"""Component contracts for save receipts and mesh preview ownership."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PySide6.QtWidgets import QApplication

from project_store import SaveReceipt
from workstation_ui.mesh_preview import MeshPreviewDialog
from workstation_ui.project_save import ProjectSaveCoordinator
from workstation_ui.session_state import _parse_recent_session_hint


class SaveCoordinatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, 'a.miwproj')
        self.doc = self.make_document('a', self.path)
        self.captures = []
        self.saved = []
        self.status = []
        self.workers = []
        self.coordinator = ProjectSaveCoordinator(
            capture_latest=self.capture,
            writer=lambda *_: None,
            status_changed=lambda: self.status.append(True),
            on_saved=self.saved.append,
        )
        self.coordinator.bind(self.doc)
        self.worker_patch = patch('workstation_ui.project_save.ProjectSaveWorker', self.fake_worker)
        self.worker_patch.start()
        self.addCleanup(self.worker_patch.stop)

    @staticmethod
    def make_document(name, path):
        return SimpleNamespace(document_id=name, project_path=path, study_uid=name,
                               revision=1, saved_revision=0, saved_at='',
                               series={'s': SimpleNamespace(source_binding={'digest': name})})

    def capture(self):
        snap = SimpleNamespace(manifest={'document_id': self.doc.document_id,
                                         'revision': self.doc.revision})
        self.captures.append(snap)
        return snap, self.doc.project_path

    def fake_worker(self, snapshot, path, generation, writer, parent):
        worker = SimpleNamespace(snapshot=snapshot, path=path, generation=generation,
                                 writer=writer, receipt=None, error=None,
                                 finished=SimpleNamespace(connect=lambda *_: None),
                                 start=lambda: None, deleteLater=lambda: None)
        self.workers.append(worker)
        return worker

    @staticmethod
    def receipt(worker, *, document_id=None, revision=None, path=None):
        manifest = worker.snapshot.manifest
        return SaveReceipt(path=path or worker.path,
                           document_id=document_id or manifest['document_id'],
                           revision=manifest['revision'] if revision is None else revision,
                           saved_at='2026-10-29T00:00:00+08:00')

    def test_coalesces_latest_revision_and_only_records_current(self):
        self.assertTrue(self.coordinator.start())
        first = self.workers[-1]
        self.doc.revision = 2
        self.assertTrue(self.coordinator.start())
        self.assertTrue(self.coordinator.start())
        self.assertEqual(len(self.captures), 1)
        first.receipt = self.receipt(first)
        self.coordinator.finished(first)
        self.assertEqual(self.doc.saved_revision, 1)
        self.assertEqual(self.saved, [])
        self.assertEqual(len(self.captures), 2)
        second = self.workers[-1]
        second.receipt = self.receipt(second)
        self.coordinator.finished(second)
        self.assertEqual(self.doc.saved_revision, 2)
        self.assertEqual(self.saved, [self.doc])
        self.assertIsNone(self.coordinator.worker)

    def test_failure_does_not_retry_pending_same_document(self):
        self.coordinator.start()
        worker = self.workers[-1]
        self.coordinator.start()
        worker.error = 'disk full'
        self.coordinator.finished(worker)
        self.assertEqual(self.coordinator.last_error, 'disk full')
        self.assertEqual(self.doc.saved_revision, 0)
        self.assertEqual(len(self.workers), 1)
        self.assertFalse(self.coordinator.pending)

    def test_new_document_and_old_generation_cannot_apply_stale_receipt(self):
        self.coordinator.start()
        old_worker = self.workers[-1]
        old_doc = self.doc
        self.doc = self.make_document('b', os.path.join(self.temp.name, 'b.miwproj'))
        self.coordinator.bind(self.doc)
        self.coordinator.start()  # queue the new document without capturing it yet
        old_worker.receipt = self.receipt(old_worker)
        self.coordinator.finished(old_worker)
        self.assertEqual(old_doc.saved_revision, 0)
        self.assertEqual(self.doc.saved_revision, 0)
        self.assertEqual(self.workers[-1].snapshot.manifest['document_id'], 'b')
        self.assertEqual(self.saved, [])

    def test_forged_identity_revision_and_path_are_rejected_before_mutation(self):
        for forged in ({'document_id': 'wrong'}, {'revision': 99},
                       {'path': os.path.join(self.temp.name, 'other.miwproj')}):
            with self.subTest(forged=forged):
                self.coordinator.start()
                worker = self.workers[-1]
                worker.receipt = self.receipt(worker, **forged)
                self.coordinator.finished(worker)
                self.assertEqual(self.doc.saved_revision, 0)
                self.assertEqual(self.doc.project_path, self.path)
                self.assertEqual(self.doc.saved_at, '')
                self.assertEqual(self.saved, [])
                self.assertIn('receipt does not match', self.coordinator.last_error)

    def test_path_invalidation_blocks_old_worker(self):
        self.coordinator.start()
        worker = self.workers[-1]
        self.doc.project_path = os.path.join(self.temp.name, 'new.miwproj')
        self.coordinator.invalidate_path()
        worker.receipt = self.receipt(worker)
        self.coordinator.finished(worker)
        self.assertEqual(self.doc.saved_revision, 0)
        self.assertEqual(self.workers[-1].path, self.doc.project_path)


class MeshAndParserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_export_passes_original_mesh(self):
        vertices = np.array([[0., 0., 0.], [1., 0., 0.], [0., 1., 0.]])
        faces = np.array([[0, 1, 2]])
        coarse_vertices, coarse_faces = vertices[:2], np.empty((0, 3), dtype=int)
        exported = []
        stats = {'surface_area_mm2': 100, 'volume_mm3': 1000,
                 'sphericity': 0.4, 'n_faces': 1}
        with patch('workstation_ui.mesh_preview.mesh3d.decimate_vertex_clustering',
                   return_value=(coarse_vertices, coarse_faces)), patch(
                       'workstation_ui.mesh_preview.mesh3d.render_mesh',
                       return_value=np.zeros((360, 360, 4), dtype=np.uint8)):
            dialog = MeshPreviewDialog(vertices, faces, stats, name='test', rgb=(1, 2, 3),
                                       english=True, export_callback=lambda *a: exported.append(a),
                                       style='', parent=None)
            dialog.view.set_angles(90, 0)
            dialog._export()
        self.assertEqual(exported[0][0], 'test')
        self.assertIs(exported[0][1], vertices)
        self.assertIs(exported[0][2], faces)

    def test_recent_hint_parser_remains_qt_free(self):
        import ast
        from pathlib import Path
        source = Path(__file__).resolve().parents[1] / 'workstation_ui' / 'session_state.py'
        tree = ast.parse(source.read_text())
        roots = {node.module.split('.')[0] for node in ast.walk(tree)
                 if isinstance(node, ast.ImportFrom) and node.module}
        roots |= {alias.name.split('.')[0] for node in ast.walk(tree)
                  if isinstance(node, ast.Import) for alias in node.names}
        self.assertNotIn('PySide6', roots)
        with self.assertRaisesRegex(ValueError, 'Unsupported recent session schema'):
            _parse_recent_session_hint('{"schema":2}')


if __name__ == '__main__':
    unittest.main()
