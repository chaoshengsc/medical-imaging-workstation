"""Offscreen UI regression for 3D availability on the selected paint target."""

import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtWidgets import QApplication

from main import MedicalViewer


class MeshTargetAvailability(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.viewer = MedicalViewer(autosave=False)
        self.addCleanup(self._close_viewer)
        self.viewer.volume_mask = np.zeros((3, 8, 8), dtype=np.uint8)
        self.viewer.volume_mask[1, 3:5, 3:5] = 5
        self.viewer.canonical_orientation = True
        self.viewer.inplane_spacing_valid = True
        self.viewer.uniform_z_geometry_valid = True
        self.viewer._update_organ_stats()
        self.viewer.cb_paint_target.addItem("label 5", 5)

    def _close_viewer(self):
        self.viewer.study_document = None
        self.viewer.close()

    def test_current_target_controls_button_without_rendering(self):
        v = self.viewer
        self.assertEqual(v.cb_paint_target.currentData(), 255)
        self.assertFalse(v.btn_mesh3d.isEnabled())
        v.cb_paint_target.setCurrentIndex(v.cb_paint_target.findData(5))
        self.assertTrue(v.btn_mesh3d.isEnabled())
        v.cb_paint_target.setCurrentIndex(v.cb_paint_target.findData(255))
        self.assertFalse(v.btn_mesh3d.isEnabled())

    def test_lesion_layer_manual_target_mapping_is_retained(self):
        v = self.viewer
        v.active_series_uid = "synthetic-series"
        layer = SimpleNamespace(kind="lesion")
        record = SimpleNamespace(active_layer_id="lesion", layers={"lesion": layer})
        v.study_document = SimpleNamespace(series={v.active_series_uid: record})
        v.btn_mesh3d.setEnabled(v._mesh3d_ready())
        self.assertTrue(v.btn_mesh3d.isEnabled())
        lid, mapped = v._selected_mesh_mask()
        self.assertEqual(lid, 255)
        self.assertTrue((mapped == 255).any())
        self.assertTrue((v.volume_mask == 5).any())


if __name__ == "__main__":
    unittest.main()
