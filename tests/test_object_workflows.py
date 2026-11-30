"""User-facing object, fat export and reconstruction regressions using generated CT."""

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import SimpleITK as sitk
from PIL import Image
from pydicom import dcmread
from pydicom.uid import generate_uid
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialogButtonBox,
    QLabel,
    QMessageBox,
    QPushButton,
    QSlider,
)
from test_gui import _write_min_dcm

import recon
from main import MedicalViewer
from project_store import capture_project_snapshot, load_project_snapshot, save_project_snapshot
from workstation_ui.object_masks import (
    _exclude_exterior_ramps,
    export_object,
    fat_mask,
    propagate_seed,
)


class ObjectWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        dcm = self.root / "ct"
        dcm.mkdir()
        series, study = generate_uid(), generate_uid()
        yy, xx = np.ogrid[:64, :64]
        for z in range(9):
            plane = np.full((64, 64), -1000, np.int16)
            for x in (16, 48):
                plane[(yy - 31) ** 2 + (xx - x) ** 2 <= 12**2] = 40
                radius = max(0, 7 - abs(z - 4) * 2)
                if radius > 0:
                    plane[(yy - 31) ** 2 + (xx - x) ** 2 <= radius**2] = -110
            plane[59:62, :] = -110  # detached table
            _write_min_dcm(
                str(dcm / f"{z}.dcm"),
                plane.shape,
                series,
                z * 2.0,
                z + 1,
                pixels=plane,
                intercept=0,
                rescale_type="HU",
                pixel_spacing=(1.5, 1),
                study_uid=study,
            )
        self.v = MedicalViewer(autosave=False)
        self.v.persistence_dir = str(self.root / "cache")
        self.v._kickoff_ai = lambda: None
        self.v.load_data(str(dcm))
        self.v.show()
        self.app.processEvents()
        self.source = self.v._active_source
        self.addCleanup(self.v.close)

    def test_named_objects_and_export_roundtrip(self):
        v = self.v
        doc, rec, _ = v._object_context()
        for name, x in [("Left", 16), ("Right", 48)]:
            v.btn_new_lesion.click()
            layer = rec.layers[rec.active_layer_id]
            layer.display_name = name
            ids = [np.ravel_multi_index((z, 31, x), self.source.volume.shape) for z in (3, 4)]
            doc.edit_mask(self.source.series_uid, ids, 255)
        left, right = list(rec.layers.values())[-2:]
        self.assertNotEqual(left.color_hex, right.color_hex)
        path = self.root / "two.miwproj"
        save_project_snapshot(capture_project_snapshot(doc), path)
        reopened = load_project_snapshot(path)
        restored = reopened.series[self.source.series_uid].layers[left.layer_id]
        self.assertEqual((restored.display_name, restored.color_hex), ("Left", left.color_hex))
        v.clinical_sections.setCurrentIndex(0)
        QTest.keyClick(v.views[1]["view"].viewport(), Qt.Key_S)
        self.app.processEvents()
        self.assertTrue(v.btn_pick_object.isChecked())
        vd = v.views[1]
        v.slider_slice.setValue(4)
        self.app.processEvents()
        view = vd["view"]
        pixel = view.mapFromScene(16.5, 31.5)
        QTest.mouseClick(view.viewport(), Qt.LeftButton, pos=pixel)
        self.assertEqual(rec.active_layer_id, left.layer_id)
        with patch(
            "workstation_ui.object_tools.QFileDialog.getExistingDirectory",
            return_value=str(self.root),
        ):
            v.btn_export_object.click()
        (output,) = self.root.glob("Left-*")
        loaded = sitk.ReadImage(str(output / "mask.nrrd"))
        np.testing.assert_array_equal(sitk.GetArrayFromImage(loaded), left.mask)
        np.testing.assert_allclose(
            loaded.TransformIndexToPhysicalPoint((16, 31, 4)),
            (self.source.affine @ (16, 31, 4, 1))[:3],
        )
        self.assertEqual(len(list((output / "slices").glob("*.png"))), 9)
        self.assertFalse(sitk.GetArrayFromImage(loaded)[:, 31, 48].any())

    def test_body_regions_padding_and_exports(self):
        source = self.source
        mask = fat_mask(source)
        self.assertEqual(mask[4, 31, 16], 1)
        self.assertEqual(mask[4, 31, 48], 1)
        self.assertFalse(mask[:, 59:].any())
        source.datasets[4].PixelPaddingValue = -109
        source.datasets[4].PixelPaddingRangeLimit = -111
        self.assertFalse(fat_mask(source)[4].any())
        directory = export_object(
            self.root, source, mask, "fat", details={"lower_hu": -190, "upper_hu": -30}
        )
        with (directory / "measurements.csv").open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[-1]["slice_1_based"], "TOTAL")
        self.assertAlmostEqual(float(rows[-1]["volume_ml"]), mask.sum() * 3 / 1000)
        self.assertEqual(
            json.loads((directory / "manifest.json").read_text())["shape_zyx"], [9, 64, 64]
        )
        self.assertNotEqual(directory, export_object(self.root, source, mask, "fat", details={}))

    def test_curved_dense_support_keeps_three_limbs_and_soft_tissue(self):
        from pydicom import dcmread

        from study_data import SeriesVolume

        yy, xx = np.ogrid[:132, :162]
        depth = np.where(
            yy < 48,
            np.abs(np.abs(xx - 80) - 62),
            np.abs(np.hypot(yy - 48, xx - 80) - 62),
        )
        shell = (yy >= 16) & (depth <= 3)
        dense = shell & (depth <= 2)
        partial_volume = shell & ~dense
        plane = np.full((132, 162), -1000, dtype=np.int16)
        fat = np.zeros(plane.shape, dtype=bool)
        for y, x, radius_y, radius_x in [(43, 80, 22, 36), (79, 54, 9, 12), (79, 106, 11, 9)]:
            radius = ((yy - y) / radius_y) ** 2 + ((xx - x) / radius_x) ** 2
            plane[radius <= 1] = 40
            fat |= (radius <= .90) & (radius >= .55)
        plane[fat] = -110
        plane[partial_volume] = -110
        series, study = generate_uid(), generate_uid()
        datasets = []
        for z, core_hu in enumerate([400, 35, 400]):
            plane[dense] = core_hu
            # Only the two small limbs remain on the final slice; the shell is largest.
            if z == 2:
                plane[:66, 42:119] = -1000
            path = self.root / f"curved-support-{z}.dcm"
            _write_min_dcm(
                str(path), plane.shape, series, z * 2, z + 1, pixels=plane,
                intercept=0, rescale_type="HU", pixel_spacing=(0.8, 0.6), study_uid=study,
            )
            datasets.append(dcmread(path))
        source = SeriesVolume.from_datasets(datasets)
        result = fat_mask(source).astype(bool)
        self.assertTrue(result[:2, fat].all())
        self.assertTrue(result[2, fat & (yy >= 66)].all())
        self.assertFalse(result[[0, 2]][:, partial_volume].any())
        # Same shell geometry with a soft-tissue core is insufficient to reject it.
        self.assertGreater(np.count_nonzero(result[1] & partial_volume), 0.90 * partial_volume.sum())

    def test_detached_partial_volume_rail_needs_clearance_and_continuous_core(self):
        from pydicom import dcmread

        from study_data import SeriesVolume

        yy, xx = np.ogrid[:145, :150]
        body_radius = ((yy - 75) / 30) ** 2 + ((xx - 82) / 25) ** 2
        body_fat = (body_radius <= .9) & (body_radius >= .55)
        series, study = generate_uid(), generate_uid()
        datasets, edges = [], []
        for z, (x0, long_core, half_width) in enumerate(
            [(22, True, 3), (52, True, 3), (22, False, 3), (22, True, 8)]
        ):
            plane = np.full((145, 150), -1000, dtype=np.int16)
            plane[body_radius <= 1] = 35
            plane[body_fat] = -110
            center = x0 + np.rint(8 * ((yy - 75) / 45) ** 2).astype(int)
            offset = np.abs(xx - center)
            rail = (yy >= 30) & (yy <= 120) & (offset <= half_width)
            edge = rail & (offset == half_width)
            plane[rail] = 30
            plane[edge] = -100
            spine = rail & (offset <= 1)
            if not long_core:
                spine &= (yy % 20) < 10
            plane[spine] = 300
            path = self.root / f"thin-rail-{z}.dcm"
            _write_min_dcm(
                str(path), plane.shape, series, z * 2, z + 1, pixels=plane, intercept=0,
                rescale_type="HU", pixel_spacing=(0.70, 0.60), study_uid=study,
            )
            datasets.append(dcmread(path))
            edges.append(edge)
        result = fat_mask(SeriesVolume.from_datasets(datasets)).astype(bool)
        self.assertTrue(result[:, body_fat].all())
        self.assertFalse(result[0, edges[0]].any())
        # Preserve the close, discontinuous-core, and thicker limb-like controls.
        for k in (1, 2, 3):
            self.assertGreater(np.count_nonzero(result[k] & edges[k]), .9 * edges[k].sum())

    def test_moderate_paired_rails_preserve_unconfirmed_tissue(self):
        from pydicom import dcmread

        from study_data import SeriesVolume

        yy, xx = np.ogrid[:220, :220]
        radius = ((yy - 110) / 56) ** 2 + ((xx - 110) / 36) ** 2
        small_limb = (yy - 59) ** 2 + (xx - 153) ** 2
        expected_fat = ((radius >= .58) & (radius <= .91)) | (
            (small_limb >= 15) & (small_limb <= 40)
        )
        settings = ["outboard", "no_bridge", "inboard", "single", "same_side", "clipped", "padding", "body_bridge"]
        series, study = generate_uid(), generate_uid()
        datasets, rail_edges, small_edges = [], [], []
        for z, setting in enumerate(settings):
            plane = np.full((220, 220), -1000, dtype=np.int16)
            plane[(radius <= 1) | (small_limb <= 49)] = 35
            plane[expected_fat] = -110
            # A thin, air-dominated edge may be linked through less dense material.
            small_x = (54 if setting == "inboard" else 21) + ((yy - 70) * 7 // 43)
            small = (yy >= 70) & (yy <= 113) & (np.abs(xx - small_x) <= 2)
            fat_edge = small & (xx == small_x + 2)
            if setting != "no_bridge":
                plane[92, 20:62] = -800
            if setting == "body_bridge":
                plane[92, 62:90] = np.maximum(plane[92, 62:90], -800)
            plane[small] = -350
            plane[fat_edge] = -105
            plane[92, int(small_x[92, 0])] = 35
            positions = [40]
            if setting != "single":
                positions.append(16 if setting == "same_side" else 180)
            for side, position in enumerate(positions):
                center = position + np.rint(12 * ((yy - 110) / 75) ** 2).astype(int)
                top = 0 if side and setting == "clipped" else 35
                rail = (yy >= top) & (yy <= 185) & (np.abs(xx - center) <= 4)
                edge = rail & (np.abs(xx - center) == 4)
                plane[rail] = 135
                plane[edge] = -110
                if not side:
                    rail_edges.append(edge)
            small_edges.append(fat_edge)
            path = self.root / f"paired-rails-{z}.dcm"
            _write_min_dcm(
                str(path), plane.shape, series, z * 2, z + 1, pixels=plane, intercept=0,
                rescale_type="HU", pixel_spacing=(.55, .5), study_uid=study,
            )
            ds = dcmread(path)
            if setting == "padding":
                ds.PixelPaddingValue = -800
            datasets.append(ds)
        result = fat_mask(SeriesVolume.from_datasets(datasets)).astype(bool)
        self.assertTrue(result[:, expected_fat].all())
        for z, setting in enumerate(settings):
            with self.subTest(setting=setting):
                if setting in {"single", "same_side", "clipped"}:
                    self.assertGreater(np.count_nonzero(result[z] & rail_edges[z]), .8 * rail_edges[z].sum())
                else:
                    self.assertFalse((result[z] & rail_edges[z]).any())
                if setting == "outboard":
                    self.assertFalse((result[z] & small_edges[z]).any())
                elif setting != "same_side":
                    self.assertGreater(np.count_nonzero(result[z] & small_edges[z]), .8 * small_edges[z].sum())

    def test_soft_tissue_scope_and_restoration(self):
        from workstation_ui.object_tools import FatReviewImage

        folder = self.root / "marrow"
        folder.mkdir()
        yy, xx = np.ogrid[:64, :80]
        plane = np.full((64, 80), 38, np.int16)
        for x in (0, 18, 41, 65):
            radius = (yy - 28)**2 + (xx - x)**2
            plane[radius <= 36] = 680
            plane[radius <= 16] = -105
            if x != 41:
                plane[27:29, max(0, x-1):x+1] = 175  # internal mineral support
        plane[28, 65:72] = -105  # open cortical wall
        plane[42, 14:70] = -105  # normal thin extraosseous fat
        series = generate_uid()
        for z in range(3):
            _write_min_dcm(
                str(folder / f"{z}.dcm"), plane.shape, series, z + 1, z + 1,
                pixels=plane, intercept=0, rescale_type="HU", pixel_spacing=(1, 1),
            )
        self.v.load_data(str(folder))
        self.v.slider_slice.setValue(1)
        src = self.v._active_source
        broad = fat_mask(src)
        soft = fat_mask(src, soft_tissue_only=True)
        self.assertTrue(broad[:, 29, 18].all())
        self.assertFalse(soft[:, 29, 18].any())
        for x in (1, 41, 65):
            self.assertTrue(soft[:, 29, x].all())  # cropped, uniform canal, open wall
        self.assertTrue(soft[:, 42, 14:70].all())
        self.assertFalse(self.v.fat_soft_tissue.isChecked())
        self.v.fat_soft_tissue.click()
        def restore():
            dialog = QApplication.activeModalWidget()
            mode = dialog.findChild(QComboBox)
            mode.setCurrentIndex(2)
            image = dialog.findChild(FatReviewImage)
            image.region_selected.emit(29, 30, 18, 19)
            next(q for q in dialog.findChildren(QPushButton) if "导出" in q.text() or "Export" in q.text()).click()
            dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Close).click()
        QTimer.singleShot(0, restore)
        with patch("workstation_ui.object_tools.QFileDialog.getExistingDirectory", return_value=str(self.root)), patch.object(QMessageBox, "information"):
            self.v.btn_fat.click()
        (bundle,) = self.root.glob("fat-*")
        saved = sitk.GetArrayFromImage(sitk.ReadImage(str(bundle / "mask.nrrd")))
        soft[1, 29, 18] = 1
        np.testing.assert_array_equal(soft, saved)
        manifest = json.loads((bundle / "manifest.json").read_text())
        self.assertEqual(manifest["measurement_scope"], "soft_tissue_excluding_supported_marrow")
        self.assertEqual(manifest["method_version"], "mui-ct-fat-body-threshold-v12")
        self.assertEqual(manifest["review_edits"][0]["action"], "restore_hu")
        with (bundle / "measurements.csv").open(encoding="utf-8-sig") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual({row["method_version"] for row in rows}, {"mui-ct-fat-body-threshold-v12"})
        self.assertEqual({row["measurement_scope"] for row in rows}, {"soft_tissue_excluding_supported_marrow"})
        self.assertEqual(int(rows[1]["voxels"]), np.count_nonzero(saved[1]))
        with Image.open(bundle / "slices" / "00002.png") as png:
            np.testing.assert_array_equal(np.asarray(png) != 0, saved[1] != 0)

    def test_intermediate_gas_requires_enclosed_observed_pocket(self):
        from workstation_ui.object_masks import _exclude_air_transitions

        # Observe this profile across an internal pocket. Its near-side gas is
        # mixed, while a pure-air core still exists behind it.
        plane = np.full((48, 74), 40.0, np.float32)
        plane[6:-6, 10:28] = -950
        plane[6:-6, 28:33] = [-530, -510, -345, -102, 12]
        raw = (plane >= -190) & (plane <= -30)
        valid = np.ones_like(raw)
        self.assertFalse(_exclude_air_transitions(raw, plane, valid, (0.5, 0.5))[16, 31])
        for mode in ("outside", "padding", "no_core"):
            image, observed = plane.copy(), valid.copy()
            if mode == "outside":
                image[16, :12] = -950
            elif mode == "padding":
                observed[16, 20] = False
            else:
                image[image < -650] = -530
            with self.subTest(mode=mode):
                self.assertTrue(_exclude_air_transitions(raw, image, observed, (0.5, 0.5))[16, 31])

    def test_soft_tissue_internal_gas_rim_preserves_default_and_resolved_fat(self):
        from workstation_ui.object_masks import _exclude_internal_gas_rims

        folder = self.root / "internal_gas"
        folder.mkdir()
        plane = np.full((52, 60), 45, np.int16)
        plane[23:27, 22:40] = -500
        plane[27, 22:40] = -240
        plane[28, 22:40] = -105
        plane[13:18, 24:40] = -100
        series = generate_uid()
        for z in range(3):
            _write_min_dcm(
                str(folder / f"{z}.dcm"), plane.shape, series, z + 1, z + 1,
                pixels=plane, intercept=0, rescale_type="HU", pixel_spacing=(0.5, 0.5),
            )
        self.v.load_data(str(folder))
        source = self.v._active_source
        whole = fat_mask(source)
        soft = fat_mask(source, soft_tissue_only=True)
        self.assertTrue(whole[:, 28, 22:40].all())
        self.assertFalse(soft[:, 28, 22:40].any())
        self.assertTrue(soft[:, 13:18, 24:40].all())
        self.assertEqual(np.count_nonzero(whole ^ soft), 3 * 18)

        raw = (plane >= -190) & (plane <= -30)
        valid = np.ones(raw.shape, dtype=bool)
        for name, spacing in (("open", (.5, .5)), ("padding", (.5, .5)),
                              ("sharp_edge", (.5, .5)), ("coarse", (1.1, .5))):
            with self.subTest(name=name):
                hu = plane.copy()
                acquired = valid.copy()
                if name == "open":
                    hu[24, :22] = -500
                elif name == "padding":
                    acquired[24, 24] = False
                elif name == "sharp_edge":
                    hu[27, 22:40] = -500
                filtered = _exclude_internal_gas_rims(raw, hu, acquired, spacing)
                np.testing.assert_array_equal(filtered, raw)

    def test_small_gas_rim_requires_acquired_enclosure_and_preserves_fat(self):
        yy, xx = np.ogrid[:129, :129]
        gas = (yy - 64) ** 2 + (xx - 46) ** 2 <= 8 ** 2
        center_distance = (yy - 64) ** 2 + (xx - 67) ** 2
        plane = np.full((129, 129), -1000, np.int16)
        plane[9:-9, 9:-9] = 55
        plane[gas] = -925
        plane[center_distance <= 2.7 ** 2] = -100
        plane[63:65, 66:68] = -285
        plane[74:82, 65:76] = -102

        expected_rim = plane == -100
        expected_depot = plane == -102
        cases = ("enclosed", "open", "neighbor_open", "cropped", "padding", "coarse", "one_low_sample", "resolved_fat")
        for case in cases:
            with self.subTest(case=case):
                hu = plane.copy()
                spacing = (0.5, 0.5)
                template = expected_rim
                depot = expected_depot
                if case == "open":
                    hu[64, :46] = -925
                elif case == "cropped":
                    hu = hu[:, 58:]
                    template, depot = template[:, 58:], depot[:, 58:]
                elif case == "padding":
                    hu[64, 68] = -2999
                elif case == "coarse":
                    spacing = (0.5, 1.4)
                elif case == "one_low_sample":
                    hu[63:65, 66:68] = 55
                    hu[64, 67] = -285
                elif case == "resolved_fat":
                    hu[(center_distance <= 6 ** 2) & (hu == 55)] = -100

                folder = self.root / f"small_gas_{case}"
                folder.mkdir()
                series = generate_uid()
                for z in range(3):
                    path = folder / f"{z}.dcm"
                    acquired = hu
                    if case == "neighbor_open" and z == 1:
                        acquired = hu.copy()
                        acquired[64, :46] = -925
                    _write_min_dcm(
                        str(path), acquired.shape, series, z + 1, z + 1, pixels=acquired,
                        intercept=0, rescale_type="HU", pixel_spacing=spacing,
                    )
                    if case == "padding":
                        dataset = dcmread(path)
                        dataset.add_new((0x0028, 0x0120), "SS", -2999)
                        dataset.save_as(path)
                self.v.load_data(str(folder))
                source = self.v._active_source
                broad = fat_mask(source)[0].astype(bool)
                soft = fat_mask(source, soft_tissue_only=True)[0].astype(bool)
                self.assertTrue(broad[template & (hu != -2999)].all())
                self.assertTrue(soft[depot].all())
                if case == "enclosed":
                    np.testing.assert_array_equal(broad & ~soft, template)
                    custom_broad = fat_mask(source, -350, -30)
                    custom = fat_mask(source, -350, -30, soft_tissue_only=True)
                    np.testing.assert_array_equal(custom, custom_broad)
                    self.assertTrue((custom[0, 63:65, 66:68] != 0).all())
                else:
                    self.assertTrue(soft[template & (hu != -2999)].all())

    def test_dense_trabecular_marrow_needs_closed_wall_and_multiple_foci(self):
        yy, xx = np.ogrid[:81, :81]
        radius = np.hypot(yy - 40, xx - 40)
        marrow = (yy - 39) ** 2 + (xx - 39) ** 2 <= 2
        exterior_fat = (radius > 11) & (radius < 15) & (xx > 40)
        first = (yy - 43) ** 2 + (xx - 39) ** 2 <= 2
        second = (yy - 37) ** 2 + (xx - 43) ** 2 <= 2
        plane = np.full((81, 81), 40, np.int16)
        plane[radius <= 11] = 900
        plane[radius <= 8] = 330
        plane[marrow | exterior_fat] = -100
        plane[first | second] = 780

        for case in ("closed", "one_focus", "diagonal_escape"):
            with self.subTest(case=case):
                hu = plane.copy()
                if case == "one_focus":
                    hu[second] = 330
                elif case == "diagonal_escape":
                    coordinates = np.arange(41, 56)
                    hu[coordinates, coordinates] = 40
                folder = self.root / f"dense_marrow_{case}"
                folder.mkdir()
                series = generate_uid()
                for z in range(3):
                    _write_min_dcm(
                        str(folder / f"{z}.dcm"), hu.shape, series, z + 1, z + 1, pixels=hu,
                        intercept=0, rescale_type="HU", pixel_spacing=(0.5, 0.5),
                    )
                self.v.load_data(str(folder))
                source = self.v._active_source
                broad = fat_mask(source)[0].astype(bool)
                soft = fat_mask(source, soft_tissue_only=True)[0].astype(bool)
                self.assertTrue(broad[marrow].all())
                self.assertTrue(soft[exterior_fat & (hu == -100)].all())
                if case == "closed":
                    np.testing.assert_array_equal(broad & ~soft, marrow)
                    custom = fat_mask(source, -191, -30, soft_tissue_only=True)[0].astype(bool)
                    np.testing.assert_array_equal(custom, broad)
                else:
                    self.assertTrue(soft[marrow].all())

    def test_soft_tissue_filters_only_detached_aerated_support_bracketed_by_two_rails(self):
        y, x = np.ogrid[:180, :220]
        body = ((y - 72) / 30) ** 2 + ((x - 108) / 49) ** 2 <= 1
        true_fat = (y - 66) ** 2 + (x - 122) ** 2 <= 10 ** 2
        bone = (y - 77) ** 2 + (x - 91) ** 2 <= 9 ** 2
        object_area = ((y - 131) / 15) ** 2 + ((x - 105) / 20) ** 2 <= 1
        object_fat = (y - 131) ** 2 + (x - 105) ** 2 <= 10 ** 2
        first_pore = (y - 131) ** 2 + (x - 101) ** 2 <= 2 ** 2
        second_pore = (y - 131) ** 2 + (x - 109) ** 2 <= 2 ** 2
        pore = first_pore | second_pore
        object_pixels = object_fat & ~pore
        plane = np.full((180, 220), -950, np.int16)
        plane[body] = 48
        plane[true_fat] = -100
        plane[bone] = 580
        plane[34:133, 27:30] = 250
        plane[34:133, 186:189] = 250
        plane[object_area] = 8
        plane[object_fat] = -108
        plane[pore] = -290
        cases = (
            "detached_support", "one_rail", "no_pore", "tissue_connection",
            "cropped", "padding", "neighbor_tissue", "neighbor_padding", "single_pore", "solid_core",
        )
        for case in cases:
            with self.subTest(case=case):
                hu = plane.copy()
                available = true_fat
                candidate = object_pixels
                if case == "one_rail":
                    hu[34:133, 186:189] = -950
                elif case == "no_pore":
                    hu[pore] = -108
                elif case == "single_pore":
                    hu[second_pore] = -108
                elif case == "solid_core":
                    hu[object_area & ((y - 130) ** 2 + (x - 120) ** 2 <= 4 ** 2)] = 45
                elif case == "tissue_connection":
                    hu[96:120, 103:108] = -90
                elif case == "cropped":
                    hu, available, candidate = hu[:144], available[:144], candidate[:144]
                elif case == "padding":
                    hu[131, 126] = -2999

                directory = self.root / f"end_support_{case}"
                directory.mkdir()
                series = generate_uid()
                for z in range(3):
                    path = directory / f"{z}.dcm"
                    acquired = hu
                    has_padding = case == "padding"
                    if z == 2 and case in ("neighbor_tissue", "neighbor_padding"):
                        acquired = hu.copy()
                        if case == "neighbor_tissue":
                            acquired[96:120, 103:108] = -90
                        else:
                            acquired[131, 125] = -2999
                            has_padding = True
                    _write_min_dcm(
                        str(path), acquired.shape, series, z + 1, z + 1, pixels=acquired,
                        intercept=0, rescale_type="HU", pixel_spacing=(1., 1.),
                    )
                    if has_padding:
                        dataset = dcmread(path)
                        dataset.add_new((0x0028, 0x0120), "SS", -2999)
                        dataset.save_as(path)

                self.v.load_data(str(directory))
                source = self.v._active_source
                whole = fat_mask(source)[1].astype(bool)
                soft = fat_mask(source, soft_tissue_only=True)[1].astype(bool)
                self.assertTrue(whole[candidate].all())
                self.assertTrue(soft[available].all())
                if case == "detached_support":
                    np.testing.assert_array_equal(whole & ~soft, candidate)
                    custom = fat_mask(source, -191, -30, soft_tissue_only=True)[1].astype(bool)
                    np.testing.assert_array_equal(custom, whole)
                else:
                    self.assertTrue(soft[candidate].all())

    def test_surface_ramp_filter_preserves_thin_and_broad_fat_without_acquired_ramp(self):
        from workstation_ui.object_masks import _exclude_air_transitions, _exclude_native_ray_ramps

        plane = np.full((110, 120), 45, np.float32)
        plane[:, :45] = -1000
        plane[:, 45:56] = [-720, -613, -510, -415, -320, -220, -150, -70, 0, 22, 40]
        for case in ("ramp", "thin_fat", "wide_depot", "padding", "coarse"):
            with self.subTest(case=case):
                hu, valid = plane.copy(), np.ones(plane.shape, dtype=bool)
                spacing = (1.1, .5) if case == "coarse" else (.5, .5)
                if case == "thin_fat":
                    hu[:, 45:51] = -1000
                elif case == "wide_depot":
                    hu[:, 55:88] = -98
                elif case == "padding":
                    valid[:, 49] = False
                raw = valid & (hu >= -190) & (hu <= -30)
                old = _exclude_air_transitions(raw, hu, valid, spacing)
                self.assertTrue(old[55, 51:53].all())
                updated = _exclude_exterior_ramps(old, hu, valid, spacing, _exclude_native_ray_ramps)
                if case == "ramp":
                    self.assertFalse(updated[55, 51:53].any())
                    self.assertGreater(np.count_nonzero(old & ~updated), 100)
                else:
                    np.testing.assert_array_equal(updated, old)

    def test_broad_exterior_ramp_and_subcutaneous_guards(self):
        from workstation_ui.object_masks import _exclude_native_ray_ramps

        plane = np.full((128, 128), 40, np.int16)
        plane[:44] = -900
        plane[44:54] = np.array([-760, -590, -420, -280, -210, -105, -45, 0, 18, 32])[:, None]
        valid = np.ones(plane.shape, bool)
        y, x = 49, 64

        def measured(image, acquired, spacing=(.6, .6)):
            raw = acquired & (image >= -190) & (image <= -30)
            return _exclude_exterior_ramps(raw, image, acquired, spacing, _exclude_native_ray_ramps)

        # A planar exterior-air slope is still removable at unequal spacings.
        self.assertFalse(measured(plane, valid, (.6, .8))[y, x])
        for condition in ("sharp", "thin_depot", "fat_backing", "interrupted", "padding",
                          "invalid_third_sample", "field_edge", "coarse"):
            image, acquired = plane.copy(), valid.copy()
            point, spacing = (y, x), (.6, .6)
            if condition == "sharp":
                image[:49] = -900
                image[49:] = 40
                image[49] = -95
            elif condition == "thin_depot":
                image[47:51] = -100
            elif condition == "fat_backing":
                image[56:] = -100
            elif condition == "interrupted":
                image[47] = -15
            elif condition == "padding":
                acquired[46] = False
            elif condition == "invalid_third_sample":
                acquired[54] = False
            elif condition == "field_edge":
                point = y, 2
            else:
                spacing = (1.2, .6)
            with self.subTest(condition=condition):
                self.assertTrue(measured(image, acquired, spacing)[point])

    def test_coherent_skin_ramp_requires_acquired_long_surface_evidence(self):
        from workstation_ui.object_masks import _exclude_coherent_skin_ramps

        plane = np.full((140, 120), 45, np.float32)
        plane[:, :45] = -1000
        plane[:, 45:56] = [-720, -613, -510, -415, -320, -220, -150, -70, 0, 22, 40]
        for case in ("continuous_ramp", "short_ramp", "padding", "thin_fat", "fat_plateau", "coarse"):
            with self.subTest(case=case):
                hu = plane.copy()
                valid = np.ones(hu.shape, dtype=bool)
                spacing = (1.2, .5) if case == "coarse" else (.5, .5)
                if case == "short_ramp":
                    hu[:45, 51:53] = 50
                    hu[95:, 51:53] = 50
                elif case == "padding":
                    valid[:, 49] = False
                elif case == "thin_fat":
                    hu[:, 45:51] = -1000
                elif case == "fat_plateau":
                    hu[:, 49:57] = -100
                raw = valid & (hu >= -190) & (hu <= -30)
                self.assertTrue(raw[70, 51:53].all())
                result = _exclude_exterior_ramps(raw, hu, valid, spacing, _exclude_coherent_skin_ramps)
                if case == "continuous_ramp":
                    self.assertFalse(result[70, 51:53].any())
                    self.assertGreater(np.count_nonzero(raw & ~result), 250)
                else:
                    np.testing.assert_array_equal(result, raw)

    def test_coherent_skin_ramps_do_not_invent_native_hu_across_a_hard_boundary(self):
        from workstation_ui.object_masks import _exclude_coherent_skin_ramps

        plane = np.full((120, 180), 40, np.float32)
        plane[:49] = -900
        plane[49] = -100
        valid = np.ones(plane.shape, dtype=bool)
        raw = (plane >= -190) & (plane <= -30)
        for spacing in ((.65, .65), (.8, .8), (.9, .9), (1., 1.), (1.05, 1.05), (.9, .5)):
            with self.subTest(spacing=spacing):
                updated = _exclude_exterior_ramps(raw, plane, valid, spacing, _exclude_coherent_skin_ramps)
                np.testing.assert_array_equal(updated, raw)

    def test_excluded_air_transition_can_be_restored_in_preview(self):
        from workstation_ui.object_tools import FatReviewImage

        folder = self.root / "cavity"
        folder.mkdir()
        plane = np.full((64, 64), 45, np.int16)
        plane[14:50, 11:32] = -1000
        plane[14:50, 32:36] = [-720, -375, -110, 12]
        series = generate_uid()
        for z in range(5):
            _write_min_dcm(
                str(folder / f"{z}.dcm"), plane.shape, series, z + 1, z + 1,
                pixels=plane, intercept=0, rescale_type="HU", pixel_spacing=(.5, .5),
            )
        self.v.load_data(str(folder))
        self.v.slider_slice.setValue(2)
        preview = self.v._preview_volume
        observations = []

        def inspect(source, mask, *args, **kwargs):
            observations.append(bool(mask[2, 25, 34]))
            def restore():
                dialog = QApplication.activeModalWidget()
                image = dialog.findChild(FatReviewImage)
                dialog.findChild(QComboBox).setCurrentIndex(2)
                image.region_selected.emit(25, 26, 34, 35)
                observations.append(bool(mask[2, 25, 34]))
                observations.append(kwargs["fat_details"]["review_edits"][-1]["action"])
                export_button = next(button for button in dialog.findChildren(QPushButton)
                                     if "导出" in button.text() or "Export" in button.text())
                export_button.click()
                dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Close).click()
            QTimer.singleShot(0, restore)
            return preview(source, mask, *args, **kwargs)

        with (
            patch.object(self.v, "_preview_volume", side_effect=inspect),
            patch("workstation_ui.object_tools.QFileDialog.getExistingDirectory", return_value=str(self.root)),
            patch.object(QMessageBox, "information", return_value=QMessageBox.Ok),
        ):
            self.v.btn_fat.click()
        self.assertEqual(observations, [False, True, "restore_hu"])
        exported, = self.root.glob("fat-*")
        mask = sitk.GetArrayFromImage(sitk.ReadImage(str(exported / "mask.nrrd")))
        self.assertEqual(mask[2, 25, 34], 1)
        self.assertFalse(mask[1, 25, 34])
        with Image.open(exported / "slices" / "00003.png") as png:
            np.testing.assert_array_equal(np.asarray(png) != 0, mask[2] != 0)
        with (exported / "measurements.csv").open(encoding="utf-8-sig") as stream:
            rows = {row["slice_1_based"]: row for row in csv.DictReader(stream)}
        self.assertEqual(int(rows["3"]["voxels"]), np.count_nonzero(mask[2]))
        self.assertEqual(int(rows["TOTAL"]["voxels"]), np.count_nonzero(mask))
        self.assertAlmostEqual(float(rows["3"]["area_mm2"]), .25 * np.count_nonzero(mask[2]))
        self.assertEqual({row["measurement_scope"] for row in rows.values()}, {"all_fat_candidates"})
        self.assertEqual({row["method_version"] for row in rows.values()}, {"mui-ct-fat-body-threshold-v7"})
        manifest = json.loads((exported / "manifest.json").read_text())
        self.assertEqual(manifest["method_version"], "mui-ct-fat-body-threshold-v7")
        self.assertEqual(manifest["review_edits"], [{
            "slice_1_based": 3, "action": "restore_hu", "rectangle_yx_half_open": [25, 26, 34, 35],
        }])

    def test_air_tissue_transition_protects_resolved_fat_padding_and_crop(self):
        from workstation_ui.object_masks import _exclude_air_transitions

        # Values are measured left-to-right across air, an intermediate band and soft tissue.
        base = np.full((45, 65), 45.0, np.float32)
        base[:, :24] = -1000
        base[:, 24:27] = [-720, -375, -110]
        base[:, 27] = 12
        # A narrow band of fat inside tissue has support in the acquired plane.
        base[:, 41] = -110
        for mirror in (False, True):
            plane = np.fliplr(base) if mirror else base
            before = (plane >= -190) & (plane <= -30)
            result = _exclude_air_transitions(before, plane, np.isfinite(plane), (0.5, 0.5))
            result = np.fliplr(result) if mirror else result
            self.assertFalse(result[8:-8, 26].any())
            self.assertTrue(result[:, 41].all())
            self.assertTrue(result[:3, 26].all())  # unobserved/cropped boundary

        for name in ("sharp_fat", "two_pixel_fat", "skin_cap", "padding", "coarse", "no_gas_core"):
            plane = base.copy()
            valid = np.ones(plane.shape, dtype=bool)
            spacing = (0.5, 0.5)
            if name == "sharp_fat":
                plane[:, :26] = -1000  # resolved fat directly meets air without a measured ramp
            elif name == "two_pixel_fat":
                plane[:, 27] = -110
            elif name == "skin_cap":
                plane[:, 25] = 25
            elif name == "padding":
                valid[:, 24] = False
            elif name == "coarse":
                spacing = (1.7, 1.5)
            elif name == "no_gas_core":
                plane[:, :25] = -450
                plane[20, 23] = -850
            with self.subTest(name=name):
                before = (plane >= -190) & (plane <= -30)
                result = _exclude_air_transitions(before, plane, valid, spacing)
                self.assertTrue(result[:, 26].all())
        # The same transition at an internal gas pocket does not depend on outside-air connectivity.
        cavity = base.copy()
        cavity[:6] = cavity[-6:] = 45
        cavity[:, :6] = 45
        before = (cavity >= -190) & (cavity <= -30)
        self.assertFalse(_exclude_air_transitions(before, cavity, np.isfinite(cavity), (0.5, 0.5))[12:32, 26].any())

    def test_manual_object_export_excludes_padding_from_hu_statistics(self):
        source = self.source
        # Three valid samples on slice 4, only padding on slice 5, one valid on slice 6.
        source.datasets[4].PixelPaddingValue = -109
        source.datasets[4].PixelPaddingRangeLimit = -111
        mask = np.zeros(source.volume.shape, dtype=np.uint8)
        mask[3, 31, [16, 17, 26]] = 1
        mask[4, 31, 16] = 1
        mask[5, 31, 26] = 1
        dest = export_object(self.root, source, mask, "object", details={})
        with (dest / "measurements.csv").open(encoding="utf-8-sig") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(rows[4]["valid_hu_voxels"], "0")
        self.assertEqual(rows[4]["mean_hu"], "")
        self.assertEqual(rows[4]["voxels"], "1")
        self.assertEqual(rows[-1]["voxels"], "5")
        self.assertEqual(rows[-1]["valid_hu_voxels"], "4")
        self.assertAlmostEqual(float(rows[-1]["mean_hu"]), -35)
        metadata = json.loads((dest / "manifest.json").read_text())
        self.assertEqual(metadata["dicom_pixel_padding"]["by_slice"][4], [-109, -111])
        self.assertEqual(metadata["dicom_pixel_padding"]["by_slice"][3], [None, None])

    def test_fat_export_manifest_identifies_detached_shell_method(self):
        with patch.object(self.v, "_preview_volume") as preview, patch(
            "workstation_ui.object_tools.QFileDialog.getExistingDirectory", return_value=str(self.root),
        ):
            self.v.btn_fat.click()
            preview.call_args.kwargs["save"]()
        directory, = self.root.glob("fat-*")
        metadata = json.loads((directory / "manifest.json").read_text())
        self.assertEqual(metadata["method_version"], "mui-ct-fat-body-threshold-v7")
        self.assertEqual(metadata["measurement_scope"], "all_fat_candidates")

    def test_cancel_fat_measurement_does_not_show_incomplete_result(self):
        from PySide6.QtWidgets import QProgressDialog

        progress = []
        original = QProgressDialog.setValue

        def cancel_after_two(dialog, value):
            original(dialog, value)
            progress.append(value)
            if value == 2:
                dialog.cancel()

        with patch.object(QProgressDialog, "setValue", cancel_after_two), patch.object(
            self.v, "_preview_volume"
        ) as preview:
            self.v.btn_fat.click()
        self.assertEqual(progress, [0, 1, 2])
        preview.assert_not_called()

    def test_propagation_preview_cancel_apply_and_undo(self):
        v = self.v
        v.btn_new_lesion.click()
        doc, rec, layer = v._object_context()
        source, sid = self.source, self.source.series_uid
        v.slider_slice.setValue(4)
        pattern = source.volume[4] == -110
        pattern[:, 32:] = False
        pattern[59:] = False
        ids = np.flatnonzero(pattern) + 4 * 64 * 64
        doc.edit_mask(sid, ids, 255)
        v._sync_committed_edit()
        old = layer.mask.copy()
        with patch.object(v, "_preview_volume", return_value=False):
            v.btn_propagate.click()
        np.testing.assert_array_equal(layer.mask, old)
        with patch.object(v, "_preview_volume", return_value=True) as review:
            v.btn_propagate.click()
            self.assertTrue(review.called)
        self.assertTrue(layer.mask[2].any())
        self.assertLess(layer.mask[2].sum(), layer.mask[4].sum())
        self.assertFalse(layer.mask[:, :, 32:].any())
        np.testing.assert_array_equal(layer.mask[4], old[4])
        self.assertFalse(layer.mask[0].any())
        v.btn_undo.click()
        np.testing.assert_array_equal(layer.mask, old)
        with patch.object(
            v, "_preview_volume", side_effect=lambda *a, **k: (v.btn_new_lesion.click(), True)[1]
        ):
            v._propagate_object()
        np.testing.assert_array_equal(layer.mask, old)
        self.assertNotEqual(rec.active_layer_id, layer.layer_id)
        with self.assertRaises(ValueError):
            propagate_seed(source.volume, np.zeros_like(old), 4)

    def test_object_identity_copy_cancel_roundtrip_and_stale_picker(self):
        v = self.v
        sid = self.source.series_uid
        doc, rec, _ = v._object_context()
        v.btn_new_lesion.click()
        left = rec.layers[rec.active_layer_id]
        left.display_name = "Left"
        doc.edit_mask(sid, [24], 255)
        path = self.root / "left.npz"
        self.assertTrue(v.export_working_mask(str(path)))
        v.btn_new_lesion.click()
        right = rec.layers[rec.active_layer_id]
        right.display_name = "Right"
        doc.edit_mask(sid, [36], 255)
        original = right.mask.copy()
        rev = doc.revision
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No) as ask:
            self.assertFalse(v.import_working_mask(str(path)))
            self.assertEqual(ask.call_args.args[-1], QMessageBox.No)
            self.assertIn("Left", ask.call_args.args[2])
            self.assertIn("Right", ask.call_args.args[2])
        self.assertEqual(rev, doc.revision)
        np.testing.assert_array_equal(original, right.mask)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.assertTrue(v.import_working_mask(str(path)))
        np.testing.assert_array_equal(left.mask, right.mask)
        v._undo_mask_edit()
        np.testing.assert_array_equal(original, right.mask)

        def change_layer(*args):
            v.cb_layers.setCurrentIndex(v.cb_layers.findData(left.layer_id))
            return str(path), ""

        with patch("annotation_lab.QFileDialog.getOpenFileName", side_effect=change_layer):
            self.assertFalse(v.import_working_mask())
        np.testing.assert_array_equal(original, right.mask)
        self.assertTrue(v.import_working_mask(str(path)))

    def test_seed_offset_multi_anchor_and_confidence_undo(self):
        v = self.v
        v.btn_new_lesion.click()
        doc, rec, layer = v._object_context()
        source, sid = self.source, self.source.series_uid
        yy, xx = np.ogrid[:64, :64]
        disk = (yy - 31)**2 + (xx - 16)**2 <= 5**2
        volume = np.full(source.volume.shape, -45.)
        volume[:, disk] = (np.arange(9) - 4)[:, None] * 0.4
        seed = np.zeros(volume.shape, np.uint8)
        seed[4, disk] = 255
        result = propagate_seed(volume, seed, 4)
        self.assertTrue(np.all(result[:, disk] == 255))
        np.testing.assert_array_equal(result, propagate_seed(volume + 100, seed, 4))
        np.testing.assert_array_equal(propagate_seed(np.zeros_like(volume), seed, 4), seed)
        initial = seed * 0
        for z in (3, 5):
            initial[z] = (source.volume[z] == -110) & (xx < 32) & (yy < 58)
        confidence = np.full_like(seed, 247)
        doc.replace_mask(sid, initial, confidence, layer_id=layer.layer_id)
        v._sync_committed_edit()
        with patch("workstation_ui.object_tools.QInputDialog.getItem", return_value=("6", True)) as pick, \
                patch.object(v, "_preview_volume", return_value=True) as preview:
            v.btn_propagate.click()
        self.assertEqual(pick.call_args.args[3], ["4", "6"])
        np.testing.assert_array_equal(preview.call_args.kwargs["existing_slices"], initial.any(axis=(1, 2)))
        self.assertEqual(preview.call_args.args[2], 5)
        changed = layer.mask != initial
        self.assertTrue(changed[4].any() and changed[6].any())
        self.assertFalse(changed[:4].any())
        self.assertTrue((layer.confidence[changed] == 0).all())
        self.assertTrue((layer.confidence[~changed] == 247).all())
        v.btn_undo.click()
        np.testing.assert_array_equal(initial, layer.mask)
        np.testing.assert_array_equal(confidence, layer.confidence)
        with patch("workstation_ui.object_tools.QInputDialog.getItem", return_value=("", False)), \
                patch.object(v, "_preview_volume") as preview:
            v.btn_propagate.click()
            preview.assert_not_called()

    def test_propagation_dialog_distinguishes_preserved_and_new_slices(self):
        v = self.v
        seed = np.zeros_like(self.source.volume, dtype=np.uint8)
        seed[4, 28:34, 14:19] = 255
        result = seed.copy()
        result[3] = seed[4]
        colors = []

        def review():
            dialog = self.app.activeModalWidget()
            label = next(item for item in dialog.findChildren(QLabel) if not item.pixmap().isNull())
            slider = dialog.findChild(QSlider)
            for index in (4, 3):
                slider.setValue(index)
                img = label.pixmap().toImage()
                color = img.pixelColor(round(img.width() * 16.5/64), round(img.height() * 31.5/64))
                colors.append((color.red(), color.blue()))
            dialog.reject()

        QTimer.singleShot(0, review)
        self.assertFalse(v._preview_volume(self.source, result, 4, "Review", "Slices 4, 5",
                                           accept=True, existing_slices=seed.any(axis=(1, 2))))
        self.assertGreater(colors[0][1], colors[0][0])
        self.assertGreater(colors[1][0], colors[1][1])

    def test_outline_shortcut_visibility_and_coronal_legend(self):
        v = self.v
        v.btn_new_lesion.click()
        doc, rec, layer = v._object_context()
        layer.display_name = "Left"
        layer.mask[3, 31, 16] = 255
        v._sync_committed_edit()
        vd = v.views[1]
        view = vd["view"]
        target = view.viewport()
        v.btn_outline_object.click()
        QTest.keyClick(target, Qt.Key_S)
        self.assertTrue(v.btn_pick_object.isChecked())
        QTest.keyClick(target, Qt.Key_Escape)
        self.assertFalse(v.btn_pick_object.isChecked())
        self.assertTrue(v.btn_outline_object.isChecked())
        v.slider_slice.setValue(3)
        QTest.keyClick(target, Qt.Key_S)
        QTest.mouseClick(target, Qt.LeftButton, pos=view.mapFromScene(16.5, 31.5))
        self.assertFalse(v.btn_pick_object.isChecked())
        self.assertTrue(v.btn_outline_object.isChecked())
        before = doc.revision
        QTest.mousePress(target, Qt.LeftButton, pos=view.mapFromScene(12.5, 27.5))
        QTest.mouseMove(target, view.mapFromScene(22.5, 27.5))
        vd["chk_anno"].setChecked(False)
        self.assertFalse(view.is_drawing)
        vd["chk_anno"].setChecked(True)
        QTest.mouseRelease(target, Qt.LeftButton, pos=view.mapFromScene(17.5, 37.5))
        self.assertEqual(doc.revision, before)
        v.current_3d_pos = [1, 31, 16]
        vd["cb_plane"].setCurrentIndex(1)
        v.update_display()
        self.assertIn("Left", v.lbl_ai_legend.text())
        vd["chk_anno"].setChecked(False)
        self.assertNotIn("Left", v.lbl_ai_legend.text())

    def test_overlapping_names_cancel_restores_outline(self):
        v = self.v
        doc, rec, _ = v._object_context()
        layers = []
        for _ in range(2):
            v.btn_new_lesion.click()
            layer = rec.layers[rec.active_layer_id]
            layer.display_name = "Eye"
            doc.edit_mask(self.source.series_uid, [np.ravel_multi_index((4, 31, 16), layer.mask.shape)], 255)
            layers.append(layer)
        v._sync_committed_edit()
        v.slider_slice.setValue(4)
        v.btn_outline_object.click()
        view = v.views[1]["view"]
        target = view.viewport()
        QTest.keyClick(target, Qt.Key_S)
        with patch("workstation_ui.object_tools.QInputDialog.getItem", return_value=("", False)) as pick:
            QTest.mouseClick(target, Qt.LeftButton, pos=view.mapFromScene(16.5, 31.5))
        for choice, layer in zip(pick.call_args.args[3], layers, strict=True):
            self.assertIn(layer.color_hex, choice)
            self.assertIn(layer.lesion_id[:8], choice)
        self.assertFalse(v.btn_pick_object.isChecked())
        self.assertTrue(v.btn_outline_object.isChecked())
        self.assertEqual(rec.active_layer_id, layers[-1].layer_id)

    def test_export_cancel_stale_failure_and_retry(self):
        v = self.v
        v.btn_new_lesion.click()
        doc, rec, layer = v._object_context()
        layer.display_name = "Retry"
        doc.edit_mask(self.source.series_uid, [19], 255)
        using = "workstation_ui.object_tools.QFileDialog.getExistingDirectory"
        with patch(using, return_value=""):
            v.btn_export_object.click()
        self.assertFalse(list(self.root.glob("Retry-*")))
        with patch(using, return_value=str(self.root)), \
                patch("workstation_ui.object_masks.QImage.save", return_value=False):
            v.btn_export_object.click()
        self.assertFalse(list(self.root.glob("Retry-*")))
        with patch(using, return_value=str(self.root)):
            v.btn_export_object.click()
            v.btn_export_object.click()
        exports = list(self.root.glob("Retry-*"))
        self.assertEqual(len(exports), 2)
        for export in exports:
            self.assertTrue((export / "manifest.json").is_file())

        def changed(*args):
            v.btn_new_lesion.click()
            return str(self.root)

        with patch(using, side_effect=changed):
            v.btn_export_object.click()
        self.assertEqual(set(self.root.glob("Retry-*")), set(exports))

    def test_resume_folder_creation_reopen_and_legacy_patient_gate(self):
        v = self.v
        doc, rec, previous = v._object_context()
        source, sid = self.source, self.source.series_uid
        mask = np.zeros_like(previous.mask)
        mask[4, 31, 16:19] = [1, 255, 1]
        identity = "f" * 32
        lid = "lesion-" + identity
        new = export_object(self.root, source, mask, "左眼",
                            details={"layer_id": lid, "lesion_id": identity, "color": "#ac7321"})
        chooser = "workstation_ui.object_tools.QFileDialog.getExistingDirectory"
        with patch(chooser, return_value=str(new)):
            v.btn_import_object.click()
        self.assertEqual(rec.active_layer_id, lid)
        np.testing.assert_array_equal(rec.layers[lid].mask, mask)
        self.assertEqual((rec.layers[lid].display_name, rec.layers[lid].color_hex), ("左眼", "#ac7321"))
        unchanged = doc.revision, len(doc.history), rec.layers[lid].provenance.copy()
        rec.layers[lid].confidence = np.full_like(mask, 201)
        with patch(chooser, return_value=str(new)), patch.object(v, '_stop_ai_for_manual_edit') as stop:
            self.assertTrue(v._import_object_bundle())
            stop.assert_not_called()
        self.assertEqual(unchanged, (doc.revision, len(doc.history), rec.layers[lid].provenance))
        self.assertTrue((rec.layers[lid].confidence == 201).all())
        rec.layers[lid].confidence = None
        project = self.root / "restored.miwproj"
        save_project_snapshot(capture_project_snapshot(doc), project)
        reopened = load_project_snapshot(project)
        reopened.attach_sources([source])
        restored = reopened.undo()
        self.assertNotIn(lid, reopened.series[sid].layers)
        reopened.history.commit(reopened, restored)
        np.testing.assert_array_equal(reopened.series[sid].layers[lid].mask, mask)

        manifest = new / "manifest.json"
        meta = json.loads(manifest.read_text())
        for key in ("bundle_schema", "patient_binding_sha256", "mask_sha256"):
            del meta[key]
        manifest.write_text(json.dumps(meta))
        doc.edit_mask(sid, [5], 255)
        with patch(chooser, return_value=str(new)), patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.assertTrue(v._import_object_bundle())
        np.testing.assert_array_equal(rec.layers[lid].mask, mask)
        for ds in source.datasets:
            ds.PatientID = "DIFFERENT"
        revision = doc.revision
        with patch(chooser, return_value=str(new)):
            self.assertFalse(v._import_object_bundle())
        self.assertEqual(doc.revision, revision)
        for ds in source.datasets:
            ds.PatientID = ""
            ds.IssuerOfPatientID = "RESEARCH"
        rec.patient_id, rec.patient_issuer = "", "RESEARCH"
        with patch(chooser, return_value=str(new)):
            self.assertTrue(v._import_object_bundle())
            rec.patient_id = None
            self.assertFalse(v._import_object_bundle())
            rec.patient_id, rec.patient_issuer = "", "OTHER"
            self.assertFalse(v._import_object_bundle())
            rec.patient_issuer = None
            self.assertFalse(v._import_object_bundle())
        self.assertEqual(doc.revision, revision)
        v.btn_undo.click()
        self.assertEqual(rec.layers[lid].mask.flat[5], 255)
        v.btn_undo.click()
        v.btn_undo.click()
        self.assertNotIn(lid, rec.layers)
        self.assertEqual(rec.active_layer_id, previous.layer_id)
        with patch(chooser, return_value=str(new)):
            self.assertFalse(v._import_object_bundle())
        self.assertNotIn(lid, rec.layers)

    def test_preview_adjustable_interval_and_per_slice_exclusion(self):
        v = self.v
        v.btn_new_lesion.click()
        doc, rec, layer = v._object_context()
        sid = self.source.series_uid
        disk = (self.source.volume[4] == -110)
        disk[:, 32:] = False
        disk[59:] = False
        doc.edit_mask(sid, np.flatnonzero(disk) + 4 * disk.size, 255)
        v._sync_committed_edit()
        before = layer.mask.copy()
        observed = []

        def inspect():
            d = self.app.activeModalWidget()
            slider, check = d.findChild(QSlider), d.findChild(QCheckBox)
            buttons = d.findChild(QDialogButtonBox)
            start, end, _ = [b for b in d.findChildren(QPushButton) if b.parent() is d][:3]
            slider.setValue(2)
            end.click()
            slider.setValue(6)
            observed.append(check.isChecked())
            end.click()
            observed.append(check.isChecked())
            start.click()
            check.click()
            observed.append(buttons.button(QDialogButtonBox.Ok).isEnabled())
            observed.append(any("0.0 mm²" in label.text() for label in d.findChildren(QLabel)))
            check.click()
            buttons.button(QDialogButtonBox.Ok).click()

        QTimer.singleShot(0, inspect)
        v.btn_propagate.click()
        self.assertEqual(observed, [False, True, False, True])
        self.assertEqual(np.flatnonzero(layer.mask.any(axis=(1, 2))).tolist(), [4, 6])
        v.btn_undo.click()
        np.testing.assert_array_equal(layer.mask, before)

    def test_motion_guard_and_exposed_pad_keep_normal_fat(self):
        from dataclasses import replace

        yy, xx = np.ogrid[:80, :90]
        v = np.full((9, 80, 90), -45., np.float32)
        seed = np.zeros(v.shape, np.uint8)
        seed[1] = (yy - 38)**2 + (xx - 30)**2 <= 6**2
        for z, plane in enumerate(v):
            plane[(yy - 38)**2 + (xx - (30 if z < 5 else 32))**2 <= 36] = 0
        result = propagate_seed(v, seed, 1, affine=np.diag([1., 1., 2., 1.]))
        self.assertFalse(result[5:].any())
        for z, plane in enumerate(v):
            plane.fill(-45)
            plane[(yy - 38)**2 + (xx - (29 + z))**2 <= 36] = 0
        self.assertTrue(np.all(propagate_seed(v, seed, 1).astype(bool) == (v == 0)))

        tissue = ((yy - 33) / 19)**2 + ((xx - 44) / 25)**2 <= 1
        ring = tissue & (((yy - 33) / 16)**2 + ((xx - 44) / 22)**2 >= 1)
        core = (yy - 33)**2 + (xx - 44)**2 <= 4**2
        plane = np.full((80, 90), -1000, np.float32)
        plane[tissue] = 40
        plane[ring | core] = -110
        plane[52:60, 42:48] = 40
        plane[60:65, 18:71] = -110
        source = replace(self.source, volume=np.repeat(plane[None], 9, axis=0))
        out = fat_mask(source)
        self.assertFalse(out[:, 60:65, 18:71].any())
        self.assertTrue(out[:, (ring | core) & (plane == -110)].all())

    def test_fat_review_corrects_export_and_maps_last_pixel(self):
        from workstation_ui.object_tools import FatReviewImage

        v = self.v
        v.slider_slice.setValue(4)
        original = fat_mask(self.source)
        results = []

        def click_preview():
            dialog = self.app.activeModalWidget()
            label = dialog.findChild(FatReviewImage)
            box = label.image_rectangle()
            def point(x, y):
                return QPoint(box.left() + int(x * box.width() / 64), box.top() + int(y * box.height() / 64))
            combo = dialog.findChild(QComboBox)
            combo.setCurrentIndex(1)
            for attempt in range(2):
                QTest.mousePress(label, Qt.LeftButton, pos=point(11, 26))
                QTest.mouseMove(label, point(22, 37))
                QTest.mouseRelease(label, Qt.LeftButton, pos=point(22, 37))
                if attempt == 0:
                    dialog.findChildren(QPushButton)[0].click()
            button = next(b for b in dialog.findChildren(QPushButton) if "导出" in b.text() or "Export" in b.text())
            button.click()
            dialog.reject()

        def saved(source, mask, name, details, valid):
            results.append((mask.copy(), list(details["review_edits"])))

        with patch.object(v, "_write_bundle", side_effect=saved):
            QTimer.singleShot(0, click_preview)
            v.btn_fat.click()
        mask, edits = results[0]
        self.assertFalse(mask[4, 31, 16])
        self.assertTrue(mask[4, 31, 48])
        np.testing.assert_array_equal(mask[:4], original[:4])
        self.assertEqual([e["action"] for e in edits], ["exclude"])
        label = FatReviewImage((512, 1024))
        from PySide6.QtGui import QPixmap
        label.setPixmap(QPixmap(400, 200))
        label.resize(400, 200)
        label.editing = True
        coords = []
        label.region_selected.connect(lambda *args: coords.append(args))
        QTest.mousePress(label, Qt.LeftButton, pos=QPoint(0, 1))
        QTest.mouseRelease(label, Qt.LeftButton, pos=QPoint(399, 199))
        self.assertEqual(coords[0][1::2], (512, 1024))

    def test_reconstruction_options_and_mode_undo(self):
        v = self.v
        v.btn_new_lesion.click()
        before = v.study_document.revision
        v.tabs.setCurrentWidget(v.tab_recon)
        QTest.keyClick(v, Qt.Key_Z, Qt.ControlModifier)
        self.assertEqual(v.study_document.revision, before)
        v.cb_phantom_kind.setCurrentIndex(2)
        v.btn_phantom.click()
        v.btn_gen_sino.click()
        self.assertTrue(v.btn_fbp.isEnabled())
        v.cb_fbp_interp.setCurrentIndex(1)
        v.btn_fbp.click()
        self.assertFalse(v.views[4]["view"].image_item.pixmap().isNull())
        v.rad_60.click()
        self.assertIsNone(v.current_sinogram)
        self.assertFalse(v.btn_fbp.isEnabled())
        v.cb_art_method.setCurrentText("SART")
        v.cb_art_iter.setCurrentText("1")
        v.btn_art.click()
        self.assertEqual(len(v.current_theta), 60)
        self.assertGreater(np.ptp(v._last_recon_img), 0)
        self.assertTrue(np.isfinite(v._last_recon_img).all())
        with self.assertRaises(ValueError):
            recon.compute_sart(np.full((16, 4), np.nan), np.arange(4), 1)
