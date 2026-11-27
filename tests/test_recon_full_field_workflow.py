"""Reconstruction provenance and full-field regression tests via public Qt controls."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from pydicom.uid import generate_uid
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QFileDialog, QProgressBar

import recon
from main import MedicalViewer
from tests.test_gui import _write_min_dcm


class ReconstructionWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        settings = patch.dict(os.environ, {"MUI_PROJECT_SETTINGS_INI": str(self.root / "prefs.ini")})
        settings.start()
        self.addCleanup(settings.stop)
        self.v = MedicalViewer(autosave=False, project_dir=temp.name)
        self.addCleanup(self.v.close)
        self.v.show()
        self.app.processEvents()

    def open_ct(self, image, spacing=(1.0, 1.0)):
        folder = self.root / "ct"
        folder.mkdir()
        series = generate_uid()
        for z in range(3):
            _write_min_dcm(str(folder / f"{z}.dcm"), image.shape, series, z, z + 1,
                           pixels=image, pixel_spacing=spacing, intercept=0)
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(folder)), \
                patch.object(self.v, "_kickoff_ai"):
            self.v.btn_import.click()
        self.assertEqual(self.v.volume_hu.shape, (3, *image.shape))
        self.v.tabs.setCurrentIndex(1)
        self.v.rad_60.click()

    def titles(self):
        return [self.v.views[i]["title_label"].text() for i in (1, 2, 3, 4)]

    def frames(self):
        return [self.v.views[i]["view"].image_item.pixmap().toImage() for i in (1, 2, 3, 4)]

    def test_empty_phantom_language(self):
        self.v.tabs.setCurrentIndex(1)
        self.v.btn_phantom.click()
        if self.v.is_english:
            self.v.btn_lang.click()
        self.v.btn_lang.click()
        self.assertIn("Phantom", self.titles()[0])
        self.assertTrue(all("run projection" in item for item in self.titles()[1:]))
        self.assertIn("Phantom loaded", self.v.lbl_time.text())
        self.v.tabs.setCurrentIndex(0)
        self.v.btn_lang.click()
        self.v.tabs.setCurrentIndex(1)
        self.assertIn("模体", self.titles()[0])
        self.assertTrue(all("请先生成弦图" in item for item in self.titles()[1:]))
        self.assertIn("载入模体", self.v.lbl_time.text())

    def test_rectangular_edge_and_sampling(self):
        image = np.zeros((24, 60), np.int16)
        image[8:16, 2:6] = 1000
        self.open_ct(image, spacing=(1.0, 2.0))
        self.v.btn_gen_sino.click()
        projected = self.v.current_sinogram
        self.assertGreater(projected.max(), 0)
        self.assertEqual(self.frames()[0].width(), projected.shape[0])
        self.assertEqual(self.frames()[0].height(), projected.shape[0])
        # 8 rows x 4 columns is a physical square, sampled on an isotropic grid.
        visible = self.frames()[0]
        y, x = np.nonzero([[visible.pixelColor(c, r).red() > 127 for c in range(visible.width())]
                           for r in range(visible.height())])
        self.assertLessEqual(abs(np.ptp(x) - np.ptp(y)), 1)
        self.assertLess(x.mean(), visible.width() / 2)
        self.v.btn_fbp.click()
        self.assertGreater(float(np.ptp(self.v._last_recon_img)), 0)
        self.v.cb_matrix_size.setCurrentIndex(0)
        self.v.cb_art_method.setCurrentText("SART")
        self.v.btn_art.click()
        self.assertEqual(self.v.current_sinogram.shape, (16, 60))
        self.assertGreater(float(self.v.current_sinogram.max()), 0)
        self.assertGreater(float(np.ptp(self.v._last_recon_img)), 0)

    def test_real_ct_sart_roundtrip_and_latest_displayed_result(self):
        image = np.arange(24 * 60, dtype=np.int16).reshape(24, 60)
        self.open_ct(image)
        self.v.PHANTOM_N = 32
        self.v.btn_phantom.click()
        self.v.cb_matrix_size.setCurrentIndex(0)
        self.v.cb_art_method.setCurrentText("SART")
        self.v.cb_art_iter.setCurrentText("1")
        self.v.btn_art.click()
        frames, titles = self.frames(), self.titles()
        self.v.tabs.setCurrentIndex(0)
        self.v.tabs.setCurrentIndex(1)
        self.assertEqual(self.frames(), frames)
        self.assertEqual(self.titles(), titles)
        self.assertIn("16x16", titles[0])
        self.v.btn_lang.click()
        self.assertEqual(self.frames(), frames)
        self.assertNotEqual(self.titles()[1], titles[1])
        self.assertIn("16x16", self.titles()[0])
        self.assertIn("SART", self.titles()[3])
        sinogram, theta = self.v.current_sinogram.copy(), self.v.current_theta.copy()
        sart = self.v._last_recon_img.copy()
        self.v.cb_fbp_interp.setCurrentIndex(1)
        self.v.btn_fbp.click()
        _, expected = recon.compute_fbp(sinogram, theta, self.v.cb_filter.currentText().lower(),
                                        interpolation="nearest")
        self.assertIn("nearest", self.titles()[3])
        self.assertIn("FBP", self.v.btn_gen_sino.text())
        self.assertFalse(np.allclose(sart, expected))
        self.v.btn_gen_sino.click()
        np.testing.assert_allclose(self.v.current_sinogram, recon.compute_sinogram(expected, theta))
        self.assertIn("FBP", self.titles()[0])
        self.assertIn("FBP", self.titles()[1])
        self.assertTrue(self.frames()[2].isNull() and self.frames()[3].isNull())
        self.v.btn_dfr.click()
        self.assertIn("DFR", self.v.btn_gen_sino.text())
        previous_frequency = self.frames()[1]
        self.v.btn_bp.click()
        self.assertNotEqual(previous_frequency, self.frames()[1])
        self.assertTrue(self.frames()[2].isNull())
        self.assertIn("BP", self.v.btn_gen_sino.text())
        self.v.rad_120.click()
        self.assertIsNone(self.v.current_sinogram)
        self.assertTrue(self.frames()[3].isNull())
        self.assertFalse("FBP" in self.titles()[0])
        self.v.btn_gen_sino.click()
        self.assertEqual(self.v.current_sinogram.shape, (32, 120))
        self.v.btn_phantom.click()
        self.v.btn_gen_sino.click()
        self.v.btn_fbp.click()
        self.v.tabs.setCurrentIndex(0)
        self.v.slider_slice.setValue((self.v.slider_slice.value() + 1) % 3)
        self.v.tabs.setCurrentIndex(1)
        self.assertIsNone(self.v.current_sinogram)
        self.assertTrue(self.frames()[3].isNull())
        self.assertFalse(self.v.btn_fbp.isEnabled())

    def test_sinogram_image_axes_follow_angles_and_detectors(self):
        self.v.tabs.setCurrentIndex(1)
        self.v.PHANTOM_N = 32
        self.v.btn_phantom.click()
        self.v.rad_60.click()
        self.v.combo_oversample.setCurrentIndex(1)
        self.v.btn_gen_sino.click()
        data = self.v.current_sinogram
        self.assertEqual(data.shape, (32, 120))
        en = self.v.is_english
        self.assertIn("angle" if en else "横轴：角度", self.titles()[1])
        image = self.frames()[1]
        self.assertEqual((image.width(), image.height()), (120, 32))
        low, high = np.percentile(data, (1, 99))
        display = ((np.clip(data, low, high) - low) * (255.0 / (high - low))).astype(np.uint8)
        for y, x in [(3, 16), (12, 7), (15, 33), (24, 96)]:
            self.assertLessEqual(abs(image.pixelColor(x, y).red() - int(display[y, x])), 1)
        self.v.cb_matrix_size.setCurrentIndex(0)
        self.v.cb_art_method.setCurrentText("SART")
        self.v.btn_art.click()
        self.assertEqual((self.frames()[1].width(), self.frames()[1].height()), (120, 16))

    def test_sart_zero_partial_and_completed_iterations(self):
        self.v.tabs.setCurrentIndex(1)
        self.v.PHANTOM_N = 32
        self.v.btn_phantom.click()
        self.v.rad_60.click()
        self.v.cb_matrix_size.setCurrentIndex(0)
        self.v.cb_art_method.setCurrentText("SART")
        self.v.cb_art_iter.setCurrentText("5")
        self.v.btn_gen_sino.click()
        self.v.btn_fbp.click()
        frames, titles = self.frames(), self.titles()
        sino, last = self.v.current_sinogram, self.v._last_recon_img
        runtime = self.v.lbl_time.text()
        QTimer.singleShot(0, lambda: self.app.activeModalWidget().cancel())
        self.v.btn_art.click()
        self.assertEqual(self.frames(), frames)
        self.assertEqual(self.titles(), titles)
        self.assertIs(self.v.current_sinogram, sino)
        self.assertIs(self.v._last_recon_img, last)
        self.assertEqual(self.v.lbl_time.text(), runtime)
        self.assertIn("FBP", self.v.btn_gen_sino.text())

        def cancel_after_one():
            dialog = self.app.activeModalWidget()
            bar = dialog.findChild(QProgressBar)
            bar.valueChanged.connect(lambda n: dialog.cancel() if n == 1 else None)

        QTimer.singleShot(0, cancel_after_one)
        self.v.btn_art.click()
        self.assertIn("1/5it", self.titles()[3])
        partial = self.v._last_recon_img.copy()
        self.v.cb_art_iter.setCurrentText("1")
        self.v.btn_art.click()
        np.testing.assert_allclose(partial, self.v._last_recon_img)
        self.v.cb_art_iter.setCurrentText("5")
        self.v.btn_art.click()
        self.assertNotIn("/", self.titles()[3])
        self.assertIn("5it", self.titles()[3])
        self.assertFalse(np.allclose(partial, self.v._last_recon_img))

    def test_progress_events_cannot_publish_superseded_reconstruction(self):
        image = np.arange(24 * 60, dtype=np.int16).reshape(24, 60)
        self.open_ct(image)
        self.v.cb_matrix_size.setCurrentIndex(0)
        self.v.cb_art_method.setCurrentText("SART")
        self.v.cb_art_iter.setCurrentText("5")
        for name in ("btn_art", "btn_dfr"):
            self.v.btn_gen_sino.click()
            self.v.btn_fbp.click()
            next_slice = (self.v.slider_slice.value() + 1) % 3
            QTimer.singleShot(0, lambda z=next_slice: self.v.slider_slice.setValue(z))
            getattr(self.v, name).click()
            self.assertIsNone(self.v.current_sinogram, name)
            self.assertIsNone(self.v._last_recon_img, name)
            self.assertTrue(self.frames()[3].isNull(), name)
            self.assertFalse(self.v.btn_fbp.isEnabled(), name)
        # During DMR's solve dialog the clinical page can regain the viewer.
        # The small deterministic matrix isolates this handoff from multiprocessing.
        self.v.btn_gen_sino.click()
        self.v.btn_fbp.click()
        old = self.frames()
        QTimer.singleShot(0, lambda: self.v.tabs.setCurrentIndex(0))
        with patch.object(self.v, "_build_system_matrix",
                          return_value=np.zeros((16 * 60, 16 * 16), np.float32)):
            self.v.btn_dmr.click()
        self.assertFalse(self.v.recon_mode_active)
        self.v.tabs.setCurrentIndex(1)
        self.assertEqual(self.frames(), old)
        self.assertIn("FBP", self.titles()[3])

    def test_large_thin_fields_keep_all_four_edges(self):
        for shape, spacing in [((4, 16384), (1.0, 3.0)), ((16384, 4), (3.0, 1.0))]:
            image = np.zeros(shape, dtype=np.float32)
            image[0, 0] = 1
            image[-1, -1] = 2
            for n in (16, 512):
                small = recon.projection_field(image, spacing, max_side=n, fixed_grid=True)
                self.assertEqual(small.shape, (n, n))
                self.assertFalse(np.any(small[recon._circle_mask(n) == 0]))
                totals = small.sum(axis=0 if shape[0] < shape[1] else 1)
                self.assertGreater(totals[:n // 2].sum(), 0)
                self.assertAlmostEqual(totals[n // 2:].sum() / totals[:n // 2].sum(), 2.0, places=4)


if __name__ == "__main__":
    unittest.main()
