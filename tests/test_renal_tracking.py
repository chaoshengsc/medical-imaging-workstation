"""Renal contour tracking on synthetic source grids and the normal Qt workflow."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from pydicom.uid import generate_uid
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialogButtonBox,
    QLabel,
    QProgressDialog,
    QPushButton,
    QSlider,
)
from test_gui import _write_min_dcm

from main import MedicalViewer
from workstation_ui.object_tools import (
    _BoundRenalReference,
    _renal_model_grid_fits,
    _renal_optional_preview,
    _renal_search_window_contact_runs,
    _source_slice_labels,
    _verified_renal_model,
)
from workstation_ui.renal_tracking import RenalModelProposal, fuse_renal_arrays, track_renal_seed


def _phantom():
    z, y, x = np.ogrid[:23, :64, :96]
    left = ((z - 11) / 8) ** 2 + ((y - 31) / 10) ** 2 + ((x - 24) / 12) ** 2 <= 1
    right = ((z - 11) / 8) ** 2 + ((y - 31) / 10) ** 2 + ((x - 71) / 12) ** 2 <= 1
    volume = np.where(left | right, 106, -94).astype(np.int16)
    seed = np.zeros_like(volume, dtype=np.uint8)
    seed[11, left[11]] = 255
    return volume, left, right, seed


class _NoVolumeCopy(np.ndarray):
    def __getitem__(self, key):
        if self.ndim == 3 and isinstance(key, np.ndarray):
            raise AssertionError("terminal review must not gather a dense set of slice planes")
        return super().__getitem__(key)

    def copy(self, *args, **kwargs):
        if self.ndim == 3:
            raise AssertionError("optional terminal rendering must not copy the volume")
        return super().copy(*args, **kwargs)


class RenalTrackingTests(unittest.TestCase):
    def test_taper_preserves_seed_masks_and_avoids_other_side(self):
        volume, left, right, seed = _phantom()
        original = seed.copy()
        result = track_renal_seed(volume, seed, 11, affine=np.diag([0.8, 1.1, 2., 1.]))
        np.testing.assert_array_equal(seed, original)
        np.testing.assert_array_equal(result[11], original[11])
        predicted = result > 0
        heldout = np.arange(len(volume)) != 11
        self.assertGreater(2 * (predicted & left)[heldout].sum() / (predicted[heldout].sum() + left[heldout].sum()), 0.85)
        self.assertFalse((predicted & right).any())
        self.assertFalse(predicted[~left.any(axis=(1, 2))].any())
        np.testing.assert_equal(np.unique(result), [0, 255])

    def test_stops_at_manual_slice_or_lost_boundary(self):
        volume, _, _, seed = _phantom()
        affine = np.diag([0.8, 1.1, 2., 1.])
        seed[14, 30:33, 24:26] = 8
        volume[8] = 106  # uniform bright tissue is not a supported continuation
        result = track_renal_seed(volume, seed, 11, affine=affine)
        self.assertTrue(result[9:11].any())
        self.assertFalse(result[:9].any())
        np.testing.assert_array_equal(result[14:], seed[14:])
        with self.assertRaisesRegex(ValueError, 'contrast'):
            track_renal_seed(np.full_like(volume, 106), seed, 11, affine=affine)
        with self.assertRaises(ValueError):
            track_renal_seed(volume, seed, 11, affine=None)

    def test_thin_stack_does_not_interpolate_across_uniform_or_manual_plane(self):
        volume, _, _, seed = _phantom()
        affine = np.diag([0.8, 1.1, 0.5, 1.])
        volume[10] = 106
        result = track_renal_seed(volume, seed, 11, affine=affine)
        self.assertFalse(result[:11].any())
        self.assertTrue(result[12].any())
        seed[13, 40, 40] = 11
        stopped = track_renal_seed(volume, seed, 11, affine=affine)
        self.assertTrue(stopped[12].any())
        np.testing.assert_array_equal(stopped[13:], seed[13:])

    def test_growing_target_and_uniform_gaps_at_different_stride_offsets(self):
        z, y, x = np.ogrid[:37, :100, :110]
        truth = (x - 45) ** 2 + (y - 50) ** 2 < (8 + 0.30 * z) ** 2
        volume = np.where(truth, 106.0 + 0.12 * z, -90.0).astype(np.float32)
        seed = np.zeros_like(volume, dtype=np.uint8)
        seed[8, truth[8]] = 9
        for pitch in (0.5, 1.6):
            affine = np.diag([1., 1., pitch, 1.])
            healthy = track_renal_seed(volume, seed, 8, affine=affine)
            self.assertGreater(np.count_nonzero(healthy[-1]), 2 * np.count_nonzero(seed[8]))
            self.assertGreater(np.count_nonzero((healthy[-1] != 0) & truth[-1]) / truth[-1].sum(), 0.9)
            for gap in (16, 17, 18):
                for hu in (-90, 106):
                    with self.subTest(pitch=pitch, gap=gap, hu=hu):
                        damaged = volume.copy()
                        damaged[gap] = hu
                        result = track_renal_seed(damaged, seed, 8, affine=affine)
                        self.assertTrue(result[gap - 1].any())
                        self.assertFalse(result[gap:].any())

    def test_adjacent_same_side_tissue_cannot_take_over_at_pole(self):
        z, y, x = np.ogrid[:121, :112, :132]
        shape = (121, 112, 132)
        rng = np.random.default_rng(301)
        kidney = ((z - 48) / 30) ** 2 + ((y - 60) / 23) ** 2 + ((x - 43) / 21) ** 2 < 1
        for approach in (1.1, 1.5, 2.2):
            with self.subTest(approach=approach):
                center = np.maximum(45, 85 - np.maximum(z - 48, 0) * approach)
                adjacent = (((y - 55) / 25) ** 2 + ((x - center) / 23) ** 2 < 1) & (z > 53)
                volume = -90 + rng.normal(0, 5, shape).astype(np.float32)
                volume[adjacent] = 94 + rng.normal(0, 9, adjacent.sum())
                volume[kidney] = 112 + rng.normal(0, 9, kidney.sum())
                working = np.zeros(shape, np.uint8)
                working[48, kidney[48]] = 255
                # A later manual layer and an independent subsequent mark are immutable.
                working[106, 7:10, 9:11] = 19
                working[111, 4:7, 6:9] = 8
                result = track_renal_seed(volume, working, 48, affine=np.eye(4))
                np.testing.assert_array_equal(result[48], working[48])
                np.testing.assert_array_equal(result[106:], working[106:])
                predicted = result[:106] != 0
                ref = kidney[:106]
                self.assertFalse(predicted[78:].any())
                self.assertGreater(2 * np.count_nonzero(predicted & ref) / (predicted.sum() + ref.sum()), 0.95)

    def test_eccentric_polar_seed_follows_joined_lobe_in_both_directions(self):
        shape = (121, 112, 132)
        z, y, x = np.ogrid[:shape[0], :shape[1], :shape[2]]
        trunk = ((z - 48) / 39) ** 2 + ((y - 60) / 23) ** 2 + ((x - 43) / 21) ** 2 < 1
        center_x = np.maximum(45, 85 - 1.5 * np.maximum(z - 48, 0))
        lobe = (((y - 55) / 25) ** 2 + ((x - center_x) / 23) ** 2
                + (np.maximum(0, z - 77) / 30) ** 2 < 1) & (z > 53)
        kidney = trunk | lobe
        rng = np.random.default_rng(301)
        volume = -90 + rng.normal(0, 5, shape).astype(np.float32)
        volume[lobe] = 94 + rng.normal(0, 9, lobe.sum())
        volume[trunk] = 112 + rng.normal(0, 9, trunk.sum())
        for seed_index in (24, 29):
            for direction in (1, -1):
                with self.subTest(seed_index=seed_index, direction=direction):
                    seed = np.zeros(shape, np.uint8)
                    seed[seed_index, kidney[seed_index]] = 9
                    result = track_renal_seed(
                        volume[::direction], seed[::direction],
                        seed_index if direction == 1 else len(volume) - 1 - seed_index,
                        affine=np.eye(4),
                    )[::direction]
                    np.testing.assert_array_equal(result[seed_index], seed[seed_index])
                    predicted = result != 0
                    overlap = predicted & kidney
                    np.testing.assert_array_equal(overlap.any(axis=(1, 2)), kidney.any(axis=(1, 2)))
                    nonseed = np.arange(len(volume)) != seed_index
                    dice = 2 * overlap[nonseed].sum() / (predicted[nonseed].sum() + kidney[nonseed].sum())
                    self.assertGreater(dice, 0.95)
                    self.assertFalse(predicted[~kidney.any(axis=(1, 2))].any())

    def test_pole_stops_before_a_short_jump_to_distinct_tissue(self):
        shape = (39, 100, 110)
        z, y, x = np.ogrid[:shape[0], :shape[1], :shape[2]]
        kidney = ((y - 52) ** 2 + (x - 42) ** 2 < (17 - abs(z - 12) * .4) ** 2) & (z >= 2) & (z <= 20)
        for horizontal_shift, other_hu in ((13, 92), (17, 98)):
            other = (((y - 52) ** 2 + (x - 42 - horizontal_shift) ** 2
                      < (10.5 - np.maximum(z - 23, 0) * 1.1) ** 2) & (z >= 21) & (z <= 27))
            rng = np.random.default_rng(971)
            ct = -82 + rng.normal(0, 5, shape).astype(np.float32)
            ct[other] = other_hu + rng.normal(0, 7, other.sum())
            ct[kidney] = 118 + rng.normal(0, 16, kidney.sum())
            for direction in (1, -1):
                with self.subTest(shift=horizontal_shift, direction=direction):
                    self._assert_coarse_renal_track(ct, kidney, 13, direction, minimum_dice=.96, max_missed=0)

    def test_open_arc_rejects_a_large_soft_tissue_continuation(self):
        shape = (67, 142, 182)
        z, y, x = np.ogrid[:shape[0], :shape[1], :shape[2]]
        zz = 3 * z
        kidney = ((zz - 66) / 44) ** 2 + ((y - 67) / 24) ** 2 + ((x - 53) / 21) ** 2 < 1
        center = np.maximum(53, 112 - np.maximum(zz - 82, -45))
        other = (((y - 64) / 43) ** 2 + ((x - center) / 46) ** 2
                 + (np.maximum(zz - 176, 0) / 25) ** 2 < 1)
        rng = np.random.default_rng(314)
        background = -90 + rng.normal(0, 5, shape).astype(np.float32)
        mixed = background.copy()
        mixed[other] = 101 + rng.normal(0, 8, other.sum())
        # Keep the noise realization exactly the same as in the connected case.
        foreground = 110 + rng.normal(0, 10, kidney.sum())
        background[kidney] = foreground
        mixed[kidney] = foreground
        for direction in (1, -1):
            with self.subTest(direction=direction):
                self._assert_coarse_renal_track(mixed, kidney, 27, direction, minimum_dice=.9, max_missed=5)
                self._assert_coarse_renal_track(background, kidney, 27, direction, minimum_dice=.95, max_missed=1)

    def _assert_coarse_renal_track(self, volume, kidney, seed_index, direction, minimum_dice, max_missed):
        seed = np.zeros(volume.shape, np.uint8)
        seed[seed_index, kidney[seed_index]] = 9
        oriented_seed = seed_index if direction == 1 else len(volume) - 1 - seed_index
        result = track_renal_seed(
            volume[::direction], seed[::direction], oriented_seed, affine=np.diag([1., 1., 3., 1.])
        )[::direction]
        np.testing.assert_array_equal(result[seed_index], seed[seed_index])
        predicted = result != 0
        extent = kidney.any(axis=(1, 2))
        self.assertFalse(predicted[~extent].any())
        hit = predicted & kidney
        self.assertLessEqual(np.count_nonzero(extent & ~hit.any(axis=(1, 2))), max_missed)
        nonseed = np.arange(len(volume)) != seed_index
        dice = 2 * hit[nonseed].sum() / (predicted[nonseed].sum() + kidney[nonseed].sum())
        self.assertGreater(dice, minimum_dice)

    def test_cancellation_inside_terminal_review_does_not_edit_input(self):
        volume, _, _, seed = _phantom()
        original = seed.copy()
        callbacks = []

        def cancel_during_review(step):
            callbacks.append(step)
            if step >= len(volume) // 2:
                raise InterruptedError

        with self.assertRaises(InterruptedError):
            track_renal_seed(volume, seed, 11, affine=np.eye(4), progress=cancel_during_review)
        self.assertGreater(len(callbacks), 1)
        np.testing.assert_array_equal(seed, original)

    def test_steady_oblique_track_keeps_normal_growth_from_off_center_seed(self):
        z, y, x = np.ogrid[:181, :134, :188]
        center_x = 88 + (z - 90) * 0.35
        kidney = ((z - 90) / 70) ** 2 + ((y - 66) / 28) ** 2 + ((x - center_x) / 24) ** 2 < 1
        neighbour = ((z - 92) / 56) ** 2 + ((y - 95) / 14) ** 2 + ((x - 160) / 18) ** 2 < 1
        volume = np.where(kidney | neighbour, 105., -85.).astype(np.float32)
        seed = np.zeros(volume.shape, np.uint8)
        seed[132, kidney[132]] = 7
        result = track_renal_seed(volume, seed, 132, affine=np.eye(4)) != 0
        held_out = np.arange(len(seed)) != 132
        overlap = (result & kidney)[held_out].sum()
        self.assertGreater(2 * overlap / (result[held_out].sum() + kidney[held_out].sum()), 0.95)
        self.assertFalse((result & neighbour).any())
        self.assertTrue(result[30].any() and result[158].any())

    def test_progress_cancellation_does_not_edit_input(self):
        volume, _, _, seed = _phantom()
        before = seed.copy()

        def cancel(_):
            raise InterruptedError

        with self.assertRaises(InterruptedError):
            track_renal_seed(volume, seed, 11, affine=np.eye(4), progress=cancel)
        np.testing.assert_array_equal(seed, before)

    def test_model_fusion_preserves_visible_mass_and_protected_slices(self):
        z, y, x = np.ogrid[:69, :85, :126]
        right = ((z - 32) / 23) ** 2 + ((y - 41) / 18) ** 2 + ((x - 35) / 16) ** 2 <= 1
        left = ((z - 32) / 21) ** 2 + ((y - 41) / 16) ** 2 + ((x - 93) / 14) ** 2 <= 1
        mass = ((z - 32) / 6) ** 2 + ((y - 40) / 10) ** 2 + ((x - 23) / 12) ** 2 <= 1
        safe = right | mass
        labels = np.zeros(safe.shape, np.uint8)
        labels[right] = 2
        labels[left] = 3
        labels[2:7, 2:6, 1:5] = 2  # disconnected same-name island
        manual = np.zeros_like(labels)
        manual[32, safe[32]] = 17
        manual[8, 6:9, 4:8] = 9
        local = safe.astype(np.uint8) * 17
        local[8] = manual[8]
        local[47:50] = 0
        local[56:64, 39:46, 35:42] = 17
        affine = np.diag([0.9, 0.9, 3., 1.])
        local_before = local.copy()
        fused, evidence = fuse_renal_arrays(manual, local, 32, labels, affine)
        self.assertTrue(evidence["used_prior"])
        np.testing.assert_array_equal(fused[32], manual[32])
        np.testing.assert_array_equal(fused[:9], manual[:9])
        np.testing.assert_array_equal(local, local_before)
        self.assertTrue(np.all(fused[47:50].any(axis=(1, 2))))
        self.assertFalse(fused[57:].any())
        self.assertFalse((fused.astype(bool) & left).any())
        mass_outside_model = mass & ~right
        self.assertGreater(np.count_nonzero(fused[mass_outside_model]) / mass_outside_model.sum(), .86)

        unavailable = (np.zeros_like(labels), np.swapaxes(labels, 1, 2).copy().reshape(labels.shape))
        for incompatible in unavailable:
            result, fallback = fuse_renal_arrays(manual, local, 32, incompatible, affine)
            self.assertFalse(fallback["used_prior"])
            np.testing.assert_array_equal(result, local)
        reversed_direction = affine.copy()
        reversed_direction[0, 0] *= -1
        result, fallback = fuse_renal_arrays(manual, local, 32, labels, reversed_direction)
        self.assertFalse(fallback["used_prior"])
        np.testing.assert_array_equal(result, local)
        swapped = labels.copy()
        swapped[labels == 2], swapped[labels == 3] = 3, 2
        result, fallback = fuse_renal_arrays(manual, local, 32, swapped, affine)
        self.assertFalse(fallback["used_prior"])
        np.testing.assert_array_equal(result, local)

    def test_tiny_local_focus_does_not_validate_a_large_model_border(self):
        z, y, x = np.ogrid[:83, :96, :146]
        kidney = ((z - 40) / 25) ** 2 + ((y - 49) / 23) ** 2 + ((x - 38) / 18) ** 2 <= 1
        opposite = ((z - 41) / 22) ** 2 + ((y - 50) / 21) ** 2 + ((x - 102) / 16) ** 2 <= 1
        truth = kidney | opposite
        labels = np.zeros(kidney.shape, np.uint8)
        labels[kidney] = 2
        labels[opposite] = 3
        r2 = (y - 49) ** 2 + (x - 38) ** 2
        visible = np.where(truth, 105, -90).astype(np.int16)
        affine = np.diag([.9, .9, 3., 1.])
        manual = np.zeros_like(labels)
        manual[40, kidney[40]] = 17
        for stem_radius in (1.2, 12.):
            with self.subTest(stem_radius=stem_radius):
                misleading = labels.copy()
                misleading[56:66, (r2 <= stem_radius**2)[0]] = 2
                misleading[66:76, (r2 <= 12**2)[0]] = 2
                local = np.uint8(kidney) * 17
                local[66:76, (r2 <= 4)[0]] = 17
                image = visible.copy()
                image[66:76, (r2 <= 4)[0]] = 112
                candidate, evidence = fuse_renal_arrays(
                    manual, local, 40, misleading, affine, volume=image
                )
                self.assertTrue(evidence["used_prior"])
                self.assertFalse((candidate[66:].astype(bool) & ~(local[66:] != 0)).any())
                if stem_radius == 12.:
                    self.assertEqual(np.count_nonzero(candidate[66:76]), 130)

        local = np.uint8(kidney) * 17
        local[49:] = 0
        normal, _ = fuse_renal_arrays(manual, local, 40, labels, affine, volume=visible)
        self.assertGreater(np.count_nonzero((normal[49:64] != 0) & kidney[49:64]), 2500)

    def test_model_accepts_large_native_ct_only_when_inference_and_memory_fit(self):
        shape = (440, 512, 512)  # 115 million acquired voxels
        available = 8 * 1024**3
        self.assertTrue(_renal_model_grid_fits(shape, (.65, .75, .75), available))
        self.assertFalse(_renal_model_grid_fits(shape, (1.5, 1.5, 1.5), available))
        self.assertFalse(_renal_model_grid_fits(shape, (.65, .75, .75), 2 * 1024**3))
        self.assertFalse(_renal_model_grid_fits((270, 512, 512), (1.48, 1.47, 1.46), 32 * 1024**3))

    def test_model_reference_and_checkpoint_require_exact_live_bindings(self):
        volume, _, _, _ = _phantom()
        source = SimpleNamespace(
            volume=volume, patient_identity=("TEST", "QA"), source_binding={"digest": "source"},
            geometry_binding={"affine_lps": np.eye(4).tolist()},
        )
        reference = _BoundRenalReference.from_worker(source, np.zeros(volume.shape, np.uint8))
        self.assertTrue(reference.matches(source))
        self.assertFalse(reference.labels.flags.writeable)
        for attr, wrong in (("patient_identity", ("TEST", "DIFFERENT")),
                            ("source_binding", {"digest": "different SOPs"}),
                            ("geometry_binding", {"affine_lps": np.diag([2, 2, 2, 1]).tolist()})):
            original = getattr(source, attr)
            setattr(source, attr, wrong)
            self.assertFalse(reference.matches(source))
            setattr(source, attr, original)
        another_case = SimpleNamespace(**vars(source))
        self.assertFalse(reference.matches(another_case))
        with tempfile.TemporaryDirectory() as directory:
            graph = Path(directory) / "organs.onnx"
            graph.write_bytes(b"synthetic graph")
            self.assertFalse(_verified_renal_model(graph))
            weights = graph.with_suffix(".onnx.data")
            weights.write_bytes(b"synthetic weights")
            self.assertFalse(_verified_renal_model(graph))

    def test_search_window_warning_requires_sustained_contact_with_an_internal_face(self):
        candidate = np.zeros((27, 115, 140), np.uint8)
        seed = 12
        affine = np.diag([0.8, 1.25, 2., 1.])
        candidate[seed, 41:55, 52:71] = 9
        candidate[3:7, 45:76, 51:67] = 9  # sustained contact with the upper y face
        candidate[7, 42:55, 53:72] = 9
        candidate[8:11, 45:76, 51:67] = 9  # only 4 mm between first and last slice
        candidate[13:19, 44:68, 49:72] = 9  # well inside the search window
        proposed = np.flatnonzero(candidate.any(axis=(1, 2)))
        proposed = proposed[proposed != seed]
        runs = _renal_search_window_contact_runs(candidate, seed, proposed, affine)
        self.assertEqual(_source_slice_labels(runs), "4–7")
        self.assertFalse(_renal_search_window_contact_runs(
            candidate, seed, proposed, np.diag([0.8, 1.25, 1., 1.])
        ))

        at_image_edge = np.zeros_like(candidate)
        at_image_edge[seed, 40:54, 9:22] = 9
        at_image_edge[13:19, 40:54, :22] = 9
        self.assertFalse(_renal_search_window_contact_runs(at_image_edge, seed, np.arange(13, 19), affine))

    def test_qt_outline_track_preview_skip_accept_and_undo(self):
        app = QApplication.instance() or QApplication([])
        volume, _, right, _ = _phantom()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            data = directory / 'ct'
            data.mkdir()
            study, sid = generate_uid(), generate_uid()
            for index, plane in enumerate(volume):
                _write_min_dcm(str(data / f'{index}.dcm'), plane.shape, sid, index * 2., index + 1,
                               pixels=plane, study_uid=study, intercept=0, rescale_type='HU',
                               pixel_spacing=(1.1, 0.8))
            viewer = MedicalViewer(project_dir=str(directory / 'projects'), autosave=False)
            viewer._kickoff_ai = lambda: None
            self.addCleanup(viewer.close)
            viewer.load_data(str(data))
            viewer.show()
            app.processEvents()
            viewer.btn_new_lesion.click()
            viewer.slider_slice.setValue(11)
            doc, record, layer = viewer._object_context()
            self.assertTrue(viewer.btn_track_renal.isEnabled())
            viewer.btn_outline_object.click()
            view = viewer.views[1]['view']
            vertices = [(24 + 11 * np.cos(theta), 31 + 9 * np.sin(theta))
                        for theta in np.linspace(0, 2 * np.pi, 18, endpoint=False)]
            first, *rest = [view.mapFromScene(x + 0.5, y + 0.5) for x, y in vertices]
            QTest.mousePress(view.viewport(), Qt.LeftButton, pos=first)
            for point in rest:
                QTest.mouseMove(view.viewport(), point)
            QTest.mouseRelease(view.viewport(), Qt.LeftButton, pos=first)
            before = layer.mask.copy()
            self.assertGreater(np.count_nonzero(before[11]), 100)
            revision = doc.revision
            preview = viewer._preview_volume
            dialogs = []
            jumped_to = []

            rendered_notes = []

            def review(*args, accept_candidate, **kwargs):
                self.assertIn("middle of the kidney" if viewer.is_english else "肾脏中段", args[4])
                self.assertIn("by hand" if viewer.is_english else "手动补画", args[4])

                def interact():
                    dialog = QApplication.activeModalWidget()
                    buttons = dialog.findChild(QDialogButtonBox)
                    dialogs.append(dialog.windowTitle())
                    rendered_notes.extend(label.text() for label in dialog.findChildren(QLabel))
                    if accept_candidate:
                        slider = dialog.findChild(QSlider)
                        for name in ("renalReviewFirst", "renalReviewLast"):
                            jump = dialog.findChild(QPushButton, name)
                            if jump is not None:
                                jump.click()
                                jumped_to.append(slider.value())
                        slider.setValue(10)
                        dialog.findChild(QCheckBox).click()
                    buttons.button(QDialogButtonBox.Ok if accept_candidate else QDialogButtonBox.Cancel).click()
                QTimer.singleShot(0, interact)
                return preview(*args, **kwargs)

            def pause_progress_at_end(source, working, index, *, progress):
                dialog = viewer.findChild(QProgressDialog)
                dialog.show()
                app.processEvents()
                final_step = len(source.volume) - 1
                progress(final_step)
                QTimer.singleShot(0, dialog.cancel)
                progress(final_step)
                proposed = working.copy()
                proposed[index + 1] = working[index]
                return proposed

            with patch("workstation_ui.object_tools.propagate_renal_ct", side_effect=pause_progress_at_end), \
                    patch.object(viewer, "_preview_volume", return_value=False) as canceled_preview:
                viewer.btn_track_renal.click()
                canceled_preview.assert_not_called()
            self.assertEqual(doc.revision, revision)
            np.testing.assert_array_equal(layer.mask, before)
            with patch.object(viewer, '_preview_volume', side_effect=lambda *a, **k: review(*a, accept_candidate=False, **k)):
                viewer.btn_track_renal.click()
            self.assertEqual(doc.revision, revision)
            np.testing.assert_array_equal(layer.mask, before)
            with patch.object(viewer, '_preview_volume', side_effect=lambda *a, **k: review(*a, accept_candidate=True, **k)):
                viewer.btn_track_renal.click()
            self.assertEqual(dialogs, [viewer.btn_track_renal.text()] * 2)
            warning_phrase = "Tracking may stop early" if viewer.is_english else "跟踪可能提前停止"
            self.assertFalse(any(warning_phrase in note for note in rendered_notes))
            self.assertEqual(doc.revision, revision + 1)
            candidates = np.flatnonzero(np.any((layer.mask != before), axis=(1, 2)))
            self.assertEqual(jumped_to, [int(candidates[0]), int(candidates[-1])])
            self.assertFalse(layer.mask[10].any())
            self.assertTrue(layer.mask[9].any() and layer.mask[12].any())
            self.assertFalse((layer.mask.astype(bool) & right).any())
            self.assertIs(record.layers[layer.layer_id], layer)
            viewer.btn_undo.click()
            np.testing.assert_array_equal(layer.mask, before)

            upper_x = np.nonzero(before[11])[1].max() + int(np.ceil(26 / 0.8))
            touching = before.copy()
            touching[13:17, 24:36, upper_x - 5:upper_x + 1] = before.max()
            rendered_notes.clear()
            with (
                patch("workstation_ui.object_tools.propagate_renal_ct", return_value=touching),
                patch.object(viewer, "_preview_volume", side_effect=lambda *a, **k: review(*a, accept_candidate=False, **k)),
            ):
                viewer.btn_track_renal.click()
            self.assertTrue(any(warning_phrase in note and "14–17" in note for note in rendered_notes))
            np.testing.assert_array_equal(layer.mask, before)

            with (
                patch("workstation_ui.object_tools.HAS_ONNX", False),
                patch("workstation_ui.object_tools.AutoAIEngineThread") as absent_worker,
                patch.object(viewer, "_preview_volume", return_value=False) as fallback_preview,
            ):
                viewer.btn_track_renal_with_model.click()
            absent_worker.assert_not_called()
            self.assertIn("Local tracking" if viewer.is_english else "局部跟踪", fallback_preview.call_args.args[4])

            def open_fallback_for_outline(*args, **kwargs):
                def interact():
                    dialog = QApplication.activeModalWidget()
                    outline = dialog.findChild(QPushButton, "renalOutlineReviewSlice")
                    if outline is None:
                        dialog.reject()
                        return
                    rendered_notes.extend(label.text() for label in dialog.findChildren(QLabel))
                    dialog.findChild(QSlider).setValue(13)
                    outline.click()

                QTimer.singleShot(0, interact)
                return preview(*args, **kwargs)

            rendered_notes.clear()
            fallback_revision = doc.revision
            reference = _BoundRenalReference.from_worker(record.source, np.zeros_like(before))
            with (
                patch.object(viewer, "_renal_reference_for_source", return_value=(reference, "")),
                patch("workstation_ui.object_tools.propose_renal_with_reference", return_value=RenalModelProposal(touching)),
                patch.object(viewer, "_preview_volume", side_effect=open_fallback_for_outline),
            ):
                viewer.btn_track_renal_with_model.click()
            unmatched = (
                "The verified organ labels could not reliably support model assistance for this outline."
                if viewer.is_english else "已核验的器官标签不足以为此起始轮廓提供可靠的模型辅助。"
            )
            self.assertTrue(any(unmatched in note for note in rendered_notes))
            self.assertEqual(viewer.slider_slice.value(), 13)
            self.assertTrue(viewer.btn_outline_object.isChecked())
            self.assertEqual(doc.revision, fallback_revision)
            np.testing.assert_array_equal(layer.mask, before)
            viewer.slider_slice.setValue(11)

            started = []
            class WaitingWorker:
                def __init__(self, *args, **kwargs):
                    self.running = False
                    self.cancelled = False

                def start(self):
                    self.running = True
                    started.append(self)
                    dialog = viewer.findChildren(QProgressDialog)[-1]
                    QTimer.singleShot(0, dialog.cancel)

                def isRunning(self):
                    return self.running

                def cancel(self):
                    self.cancelled = True
                    self.running = False

            with (
                patch("workstation_ui.object_tools.HAS_ONNX", True),
                patch("workstation_ui.object_tools._available_renal_model_memory", return_value=16 * 1024**3),
                patch("workstation_ui.object_tools._verified_renal_model", return_value=True),
                patch("workstation_ui.object_tools.AutoAIEngineThread", WaitingWorker),
                patch.object(viewer, "_preview_volume", return_value=False) as model_preview,
            ):
                viewer.btn_track_renal_with_model.click()
            model_preview.assert_not_called()
            self.assertEqual(len(started), 1)
            self.assertTrue(started[0].cancelled)
            self.assertIsNone(viewer._renal_reference)
            np.testing.assert_array_equal(layer.mask, before)
            self._check_model_candidate_selection(viewer, doc, record, layer, before)
            self._check_optional_terminal_selection(viewer, doc, record, layer, before)
            viewer.close()
            app.processEvents()


    def test_optional_terminal_preview_preserves_existing_and_committed_slices(self):
        _, _, _, working = _phantom()
        proposed = working.copy()
        proposed[12] = working[11]
        occupied = working.any(axis=(1, 2))
        occupied[14] = True  # existing manual slice, regardless of the candidate volume
        optional_plane = np.zeros(working.shape[1:], dtype=np.uint8)
        optional_plane[24:36, 20:32] = 255
        overlays, optional = _renal_optional_preview(
            proposed.view(_NoVolumeCopy), occupied, ((11, optional_plane), (12, optional_plane),
                                                    (13, optional_plane), (14, optional_plane)),
            label=255,
        )
        np.testing.assert_array_equal(np.flatnonzero(optional), [13])
        self.assertEqual(set(overlays), {13})
        self.assertIs(overlays[13], optional_plane)
        np.testing.assert_array_equal(proposed[12], working[11])
        self.assertFalse(proposed[13:].any())

    def _check_optional_terminal_selection(self, viewer, doc, record, layer, before):
        model = before.copy()
        model[12] = before[11]
        optional_plane = np.zeros_like(before[11])
        optional_plane[26:35, 21:30] = 255
        second_plane = np.zeros_like(optional_plane)
        second_plane[27:33, 23:29] = 255
        local = model.copy()
        local[13, 26:35, 21:34] = 255
        prediction = RenalModelProposal(
            model.view(_NoVolumeCopy), (), (), True, local,
            optional_cap_planes=((11, optional_plane), (13, optional_plane)),
        )
        reference = _BoundRenalReference.from_worker(record.source, np.zeros_like(before))
        preview = viewer._preview_volume

        def review(*args, action, **kwargs):
            def interact():
                dialog = QApplication.activeModalWidget()
                notice = dialog.findChild(QLabel, "renalOptionalSlices")
                jump = dialog.findChild(QPushButton, "renalOptionalJump")
                keep = dialog.findChild(QCheckBox, "propagationKeepSlice")
                reset = dialog.findChild(QPushButton, "propagationResetSlices")
                mode = dialog.findChild(QComboBox, "renalCandidateChoice")
                slider = dialog.findChild(QSlider)
                buttons = dialog.findChild(QDialogButtonBox)
                if not all((notice, jump, keep, reset)) or (mode is None and action != "only_optional"):
                    dialog.reject()
                    return
                jump.click()
                seen.append((notice.text(), slider.value(), keep.isChecked(), keep.isEnabled()))
                if action == "second_terminal":
                    jump.click()
                    seen.append((slider.value(), keep.isChecked(), keep.isEnabled()))
                    keep.click()
                    slider.setValue(15)
                    seen.append(not keep.isEnabled())
                    jump.click()
                    seen.append((slider.value(), keep.isChecked(), keep.isEnabled()))
                    buttons.button(QDialogButtonBox.Ok).click()
                    return
                if action == "only_optional":
                    ok = buttons.button(QDialogButtonBox.Ok)
                    was_disabled = not ok.isEnabled()
                    keep.click()
                    seen.append(was_disabled and ok.isEnabled())
                    ok.click()
                    return
                image = next(label for label in dialog.findChildren(QLabel) if not label.pixmap().isNull())
                def green_at_optional_contour():
                    frame = image.pixmap().toImage()
                    return frame.pixelColor(int(25.5 / 96 * frame.width()), int(30.5 / 64 * frame.height())).green()
                if action != "default":
                    pending_green = green_at_optional_contour()
                    keep.click()
                    seen.append(pending_green > green_at_optional_contour())
                    mode.setCurrentIndex(1)
                    seen.append(not keep.isChecked())
                    keep.click()
                    mode.setCurrentIndex(0)
                    seen.append(keep.isChecked())
                    reset.click()
                    seen.append(not keep.isChecked())
                    mode.setCurrentIndex(1)
                    seen.append(keep.isChecked())
                    if action == "model":
                        mode.setCurrentIndex(0)
                        keep.click()
                    elif action == "outline":
                        dialog.findChild(QPushButton, "renalOutlineReviewSlice").click()
                        return
                buttons.button(QDialogButtonBox.Ok).click()
            QTimer.singleShot(0, interact)
            return preview(*args, **kwargs)

        for action in ("default", "model", "local", "outline", "only_optional", "second_terminal"):
            with self.subTest(action=action):
                seen = []
                revision = doc.revision
                proposal = (RenalModelProposal(
                    before.view(_NoVolumeCopy), used_model=True, optional_cap_planes=((13, optional_plane),)
                ) if action == "only_optional" else prediction)
                if action == "second_terminal":
                    proposal = RenalModelProposal(
                        model.view(_NoVolumeCopy), used_model=True, local_mask=local,
                        optional_cap_planes=((13, optional_plane), (14, second_plane)),
                    )
                with (
                    patch.object(viewer, "_renal_reference_for_source", return_value=(reference, "")),
                    patch("workstation_ui.object_tools.propose_renal_with_reference", return_value=proposal) as plan,
                    patch.object(viewer, "_preview_volume", side_effect=lambda *a, action=action, **kw: review(*a, action=action, **kw)),
                ):
                    viewer.btn_track_renal_with_model.click()
                plan.assert_called_once()
                self.assertTrue(seen)
                self.assertIn("14", seen[0][0])
                self.assertEqual(seen[0][1:], (13, False, True))
                if action == "only_optional":
                    self.assertEqual(seen[1:], [True])
                elif action == "second_terminal":
                    self.assertIn("14–15", seen[0][0])
                    self.assertEqual(seen[1:], [(14, False, True), True, (13, False, True)])
                elif action != "default":
                    self.assertEqual(seen[1:], [True] * 5)
                if action == "outline":
                    self.assertEqual(viewer.slider_slice.value(), 13)
                    self.assertEqual(doc.revision, revision)
                    np.testing.assert_array_equal(layer.mask, before)
                    continue
                self.assertEqual(doc.revision, revision + 1)
                expected = model.copy()
                if action == "model":
                    expected[13] = optional_plane
                elif action == "local":
                    expected = local
                elif action == "only_optional":
                    expected = before.copy()
                    expected[13] = optional_plane
                elif action == "second_terminal":
                    expected[14] = second_plane
                np.testing.assert_array_equal(layer.mask, expected)
                self.assertFalse(model[13:15].any())
                description = doc.history.commands[-1].description
                self.assertEqual("terminal source slices 14" in description,
                                 action not in ("default", "second_terminal"))
                self.assertEqual("terminal source slices 15" in description, action == "second_terminal")
                viewer.btn_undo.click()
                np.testing.assert_array_equal(layer.mask, before)

    def _check_model_candidate_selection(self, viewer, doc, record, layer, before):
        source = record.source
        local, assisted = before.copy(), before.copy()
        local[10, 25:37, 17:32] = 255
        local[12, 25:37, 17:32] = 255
        assisted[12, 25:37, 21:30] = 255
        assisted[13, 26:36, 22:29] = 255
        reference = _BoundRenalReference.from_worker(source, np.zeros_like(before))
        observations = []
        revision = doc.revision
        preview = viewer._preview_volume

        def review(*args, commit, **kwargs):
            def interact():
                dialog = QApplication.activeModalWidget()
                choice = dialog.findChild(QComboBox, "renalCandidateChoice")
                keep = dialog.findChild(QCheckBox, "propagationKeepSlice")
                slider = dialog.findChild(QSlider)
                buttons = dialog.findChild(QDialogButtonBox)
                if choice is not None:
                    slider.setValue(12)
                    keep.click()  # set a model-only review choice
                    choice.setCurrentIndex(1)
                    observations.append(keep.isChecked())
                    keep.click()  # deliberately omit a common slice in local mode
                    choice.setCurrentIndex(0)
                    observations.append(not keep.isChecked())
                    choice.setCurrentIndex(1)
                    observations.append(not keep.isChecked())
                    dialog.findChild(QCheckBox, "renalLocalComparison").click()
                    dialog.findChild(QPushButton, "renalReviewLast").click()
                    observations.append(slider.value())
                buttons.button(QDialogButtonBox.Ok if commit else QDialogButtonBox.Cancel).click()
            QTimer.singleShot(0, interact)
            return preview(*args, **kwargs)

        for commit in (False, True):
            with (
                patch.object(viewer, "_renal_reference_for_source", return_value=(reference, "")) as load,
                patch("workstation_ui.object_tools.propose_renal_with_reference",
                      return_value=RenalModelProposal(assisted, (13,), (10,), True, local)) as plan,
                patch.object(viewer, "_preview_volume", side_effect=lambda *a, commit=commit, **kw: review(*a, commit=commit, **kw)),
            ):
                viewer.btn_track_renal_with_model.click()
            load.assert_called_once()
            plan.assert_called_once()
            if not commit:
                self.assertEqual(doc.revision, revision)
                np.testing.assert_array_equal(layer.mask, before)
        self.assertEqual(observations, [True, True, True, 10] * 2)
        self.assertEqual(doc.revision, revision + 1)
        expected = before.copy()
        expected[10] = local[10]
        np.testing.assert_array_equal(layer.mask, expected)
        viewer.btn_undo.click()
        np.testing.assert_array_equal(layer.mask, before)

        before_handoff = doc.revision
        navigation = []

        def review_for_outline(*args, **kwargs):
            def interact():
                dialog = QApplication.activeModalWidget()
                note = dialog.findChild(QLabel, "renalUpperDisagreement")
                jump = dialog.findChild(QPushButton, "renalUpperDisagreementJump")
                outline = dialog.findChild(QPushButton, "renalOutlineReviewSlice")
                if note is None or jump is None or outline is None:
                    dialog.reject()
                    return
                jump.click()
                navigation.extend([note.text(), dialog.findChild(QSlider).value()])
                outline.click()
            QTimer.singleShot(0, interact)
            return preview(*args, **kwargs)

        with (
            patch.object(viewer, "_renal_reference_for_source", return_value=(reference, "")),
            patch("workstation_ui.object_tools.propose_renal_with_reference",
                  return_value=RenalModelProposal(assisted, (13,), (10,), True, local)),
            patch.object(viewer, "_preview_volume", side_effect=review_for_outline),
        ):
            viewer.btn_track_renal_with_model.click()
        self.assertEqual(len(navigation), 2)
        self.assertIn("13–14", navigation[0])
        self.assertEqual(navigation[1], 12)
        self.assertEqual(viewer.slider_slice.value(), 12)
        self.assertTrue(viewer.btn_outline_object.isChecked())
        self.assertEqual(doc.revision, before_handoff)
        np.testing.assert_array_equal(layer.mask, before)
