"""Source-grid regression controls for CT-supported renal pole refinement."""

import unittest

import numpy as np
from scipy import ndimage as ndi

from workstation_ui.renal_terminal_branch import (
    _proximal_tissue_margin,
    discover_renal_branch_planes,
)
from workstation_ui.renal_tracking import fuse_renal_arrays, renal_terminal_reviews


def _renal_phantom(case):
    shape = (67, 112, 138)
    zz, yy, xx = np.ogrid[: shape[0], : shape[1], : shape[2]]
    xy = (0.72, 0.67)
    sz = 5.0 if "cap" in case else 0.8
    affine = np.diag([xy[1], xy[0], sz, 1.0])
    right = ((zz - 32) / 26) ** 2 + ((yy - 57) / 19) ** 2 + ((xx - 41) / 18) ** 2 < 1
    other = ((zz - 30) / 21) ** 2 + ((yy - 54) / 15) ** 2 + ((xx - 99) / 16) ** 2 < 1
    gt = right.copy()
    m = right.copy()
    loc = right.copy()
    z = 32
    liver = np.zeros(shape, bool)
    weak = np.zeros(shape, bool)
    if "cap" in case:
        radii = np.maximum(0, 18 - np.maximum(zz - 37, 0) * 2.1)
        gt = (
            ((yy - 57) / 1.1) ** 2 + (xx - (41 + 0.45 * np.maximum(zz - 37, 0))) ** 2 < radii**2
        ) & (zz >= 10)
        m = gt.copy()
        loc = gt.copy()
        m[44:] = False
        loc[44:] = False
        weak = gt & (zz >= 44)
        if case == "cap_low_contrast":
            weak = gt & (zz >= 44)
        if case == "cap_neighbor":
            liver = (zz >= 44) & (zz <= 55) & ((yy - 57) ** 2 + (xx - 55) ** 2 <= 3.5**2)
    elif case == "model_short_local_true":
        m[:18] = False
        # First model slices also undersegment the true outline.
        for k in range(18, 27):
            m[k] = ndi.binary_erosion(m[k], iterations=max(1, (27 - k) // 2))
    elif case == "model_correct_vessel":
        liver = (zz >= 58) & (zz <= 64) & ((yy - 56) ** 2 + (xx - 47) ** 2 < 5.5**2)
        loc |= liver
    elif case == "model_correct_constant_tube":
        liver = (zz >= 58) & (zz <= 65) & ((yy - 56) ** 2 + (xx - 47) ** 2 < 5.5**2)
        loc |= liver
    elif case == "thin_bridge":
        extra = (
            (zz >= 57)
            & (zz <= 65)
            & ((yy - 57) ** 2 + (xx - 41) ** 2 < np.maximum(2, zz - 58) ** 2)
        )
        m |= extra
    ana = np.zeros(shape, np.uint8)
    ana[m] = 2
    ana[other] = 3
    if case != "model_correct_constant_tube":
        ana[liver] = 5
    rng = np.random.default_rng(122)
    ct = np.where(gt | other, 118.0, -83.0)
    ct[weak] = 71 if case != "cap_low_contrast" else -80.0
    ct[liver] = 90.0
    ct += rng.normal(0, 4, shape)
    w = np.zeros(shape, np.uint8)
    w[z, gt[z]] = 17
    loc = loc.astype(np.uint8) * 17
    if case == "cap_manual_stop":
        w[45, 34:37, 44:47] = 9
        loc[45] = w[45]
        loc[46:] = 0
    return ct.astype(np.float32), w, loc, z, ana, affine, gt, other


def _reversed_pole(uniform=False):
    height, width = 105, 125
    nz = 23
    z, y, x = np.ogrid[:nz, :height, :width]
    cy = np.array(
        [
            56.0,
            56.0,
            56.0,
            56.0,
            56.0,
            56.0,
            56.0,
            56.0,
            56.0,
            56.0,
            56.0,
            56.0,
            56.0,
            56.0,
            56.0,
            55.0,
            54.0,
            53.0,
            51.0,
            49.0,
            48.0,
            48.0,
            48.0,
        ]
    )
    cx = np.array(
        [
            50.0,
            50.0,
            50.0,
            50.0,
            50.0,
            50.0,
            50.0,
            50.0,
            50.0,
            50.0,
            50.0,
            50.0,
            50.0,
            50.0,
            50.0,
            51.0,
            52.0,
            53.0,
            55.0,
            56.0,
            56.0,
            56.0,
            56.0,
        ]
    )
    rad = np.array(
        [0, 0, 4, 7, 12, 18, 21, 23, 24, 24, 24, 24, 24, 23, 22, 21, 17, 12, 7, 5, 0, 0, 0]
    )
    target = (
        (y - cy[:, None, None]) ** 2 + (x - cx[:, None, None]) ** 2 <= rad[:, None, None] ** 2
    ) & (rad[:, None, None] > 0)
    kidney = target.copy()
    kidney[18:] = False
    kidney[18, (y[0] - 51) ** 2 + (x[0] - 55) ** 2 <= 1.5**2] = True
    labels = np.zeros(target.shape, np.uint8)
    labels[kidney] = 2
    labels[18:, 12:85, 20:118] = 5
    labels[kidney] = 2
    loc = target.copy()
    loc[18:] = False
    left = (z >= 2) & (z <= 19) & ((y - 56) ** 2 + (x - 100) ** 2 < 12**2)
    labels[left] = 3
    image = np.where(target | left, 118.0, 67.0)
    image[18:] = 99.0
    if not uniform:
        image[18:][target[18:]] = 67.0
    rng = np.random.RandomState(19)
    image = image + rng.normal(0, 6, target.shape)
    w = np.zeros_like(labels)
    w[10, target[10]] = 7
    affine = np.diag([0.65, 0.7, 5.0, 1.0])
    return w, loc.astype(np.uint8) * 7, labels, affine, image.astype("f"), target


class RenalFusionPoleTests(unittest.TestCase):
    def test_displaced_terminal_branch_requires_localized_ending_evidence(self):
        y, x = np.ogrid[:96, :96]
        main = (y - 44)**2 + (x - 44)**2 <= 20**2
        shifted = (y - 44)**2 + (x - 66)**2 <= 5**2
        target = (y - 44)**2 + (x - 44)**2 <= 10**2
        labels = np.zeros((24, *main.shape), np.uint8)
        labels[4:13, main] = 2
        labels[13:15, shifted] = 2
        fused = (labels != 0).astype(np.uint8) * 7
        working = np.zeros_like(fused)
        working[8] = fused[8]
        volume = np.full(labels.shape, 65, dtype=np.float32)
        volume[16, target] = 93
        volume[17, target] = 125
        affine = np.diag([1., 1., 5., 1.])
        reviews = ({"direction": 1, "last_accepted_z0": 14},)

        for case in ("ends", "vessel", "global_change", "other_side", "manual", "already_offered"):
            with self.subTest(case=case):
                hu, manual, organs = volume.copy(), working.copy(), labels.copy()
                reserved = ()
                if case == "vessel":
                    hu[18, target] = 150
                elif case == "global_change":
                    hu[16], hu[17] = 93, 125
                elif case == "other_side":
                    organs[15:18, target] = 3
                elif case == "manual":
                    manual[15, target] = 11
                elif case == "already_offered":
                    reserved = (16,)
                before = manual.copy()
                default, optional, _ = discover_renal_branch_planes(
                    hu, manual, fused, organs, 8, affine, 2, reviews, occupied_optional=reserved,
                )
                np.testing.assert_array_equal(manual, before)
                self.assertFalse(fused[15:].any())
                self.assertEqual([z for z, _ in default], [15, 16] if case == "ends" else [])
                self.assertEqual([z for z, _ in optional], [15, 16] if case == "vessel" else [])
                for _, plane in (*default, *optional):
                    self.assertEqual(np.unique(plane).tolist(), [0, 7])
                    self.assertGreater(np.count_nonzero((plane != 0) & target), 0.85 * target.sum())

        def canceled(value):
            self.assertEqual(value, len(working) - 1)
            raise InterruptedError

        with self.assertRaises(InterruptedError):
            discover_renal_branch_planes(volume, working, fused, labels, 8, affine, 2, reviews, progress=canceled)
        self.assertFalse(fused[15:].any())

    def test_proximal_margin_follows_branch_motion_and_respects_other_tissue(self):
        y, x = np.ogrid[:64, :64]
        radius_sq = (y - 32)**2 + (x - 37)**2
        first, second, truth = radius_sq <= 9**2, radius_sq <= 6**2, radius_sq <= 11**2
        spacing = np.array([1., 1.])
        for case in ("same_tissue", "other_kidney", "other_organ", "incompatible_hu", "stationary", "uniform"):
            with self.subTest(case=case):
                bounded_tissue = np.where(truth, 100, 52)
                hu = np.repeat(bounded_tissue[None].astype(np.float32), 8, axis=0)
                if case == "uniform":
                    hu[:] = 65
                labels = np.zeros(hu.shape, np.uint8)
                anchor_x = 37 if case == "stationary" else 29
                if case in ("other_kidney", "other_organ"):
                    labels[4, :, 38:] = 3 if case == "other_kidney" else 5
                elif case == "incompatible_hu":
                    hu[3:5, :, 46:] = -120
                grown, details = _proximal_tissue_margin(
                    hu, labels, 4, 1, np.array([32., anchor_x]), 20, spacing, first, second, 2,
                )
                if case == "same_tissue":
                    added = grown & ~first
                    self.assertGreater(added.sum(), 0)
                    self.assertLessEqual(added.sum(), 0.30 * first.sum())
                    self.assertTrue((np.nonzero(added)[1] > 37).all())
                    self.assertEqual(details["motion_mm"], 8)
                    self.assertTrue(grown[first].all())
                    self.assertFalse((grown & ~truth).any())
                else:
                    np.testing.assert_array_equal(grown, first)
                    self.assertEqual(details, {})

    def test_visible_poles_and_neighbor_boundaries(self):
        for name, hits in (
            ("model_short_local_true", 50),
            ("cap_true", 35),
            ("cap_neighbor", 35),
            ("cap_low_contrast", 33),
            ("thin_bridge", 50),
        ):
            with self.subTest(name=name):
                ct, w, local, z, labels, affine, truth, other = _renal_phantom(name)
                optional = []
                out, details = fuse_renal_arrays(w, local, z, labels, affine, volume=ct, optional_cap_planes=optional)
                hold = np.arange(len(out)) != z
                ref = truth[hold]
                offered = out.copy()
                for index, plane in optional:
                    self.assertFalse(out[index].any())
                    offered[index] = plane
                pred = offered[hold] != 0
                if name in ("cap_true", "cap_neighbor"):
                    self.assertEqual(np.count_nonzero(((out[hold] != 0) & ref).any(axis=(1, 2))), hits - 1)
                    self.assertEqual(len(optional), 1)
                self.assertEqual(np.count_nonzero((pred & ref).any(axis=(1, 2))), hits)
                self.assertFalse((pred & ~ref).any())
                np.testing.assert_array_equal(w[z], out[z])
                self.assertFalse(((out != 0) & other).any())
                self.assertTrue(details["used_prior"])

    def test_reversal_has_an_image_boundary_and_localized_anatomy(self):
        for uniform in (False, True):
            with self.subTest(uniform=uniform):
                w, l, a, A, image, target = _reversed_pole(uniform)
                out, _ = fuse_renal_arrays(w, l, 10, a, A, volume=image)
                self.assertFalse(out[20:].any())
                if uniform:
                    self.assertFalse(out[18:].any())
                else:
                    for k in (18, 19):
                        proposal = out[k] != 0
                        self.assertGreater(
                            np.count_nonzero(proposal & target[k]), 0.7 * target[k].sum()
                        )
                        self.assertGreater(
                            np.count_nonzero(proposal & target[k]), 0.9 * proposal.sum()
                        )

    def test_rejected_plane_clears_old_distal_candidates_and_preserves_manual(self):
        ct, w, local, z, labels, affine, truth, other = _renal_phantom("cap_true")
        ct[38] = 70
        local[38] = 0
        w[44, 12:16, 15:18] = 8
        local[44] = w[44]
        original = local.copy()
        out, details = fuse_renal_arrays(w, local, z, labels, affine, volume=ct)
        self.assertEqual(details["candidate_limits_0based"][1], 37)
        self.assertFalse(out[38:44].any())
        np.testing.assert_array_equal(w[44], out[44])
        np.testing.assert_array_equal(original, local)

    def test_rejected_vessel_does_not_gain_an_internal_cap(self):
        ct, w, local, z, labels, affine, truth, other = _renal_phantom("model_correct_constant_tube")
        out, details = fuse_renal_arrays(w, local, z, labels, affine, volume=ct)
        self.assertFalse(out[63:].any())
        self.assertNotIn(63, details["ct_extended_caps_z0"])

    def test_low_coverage_alone_does_not_discard_useful_anatomy(self):
        ct, w, local, z, labels, affine, truth, other = _renal_phantom("model_short_local_true")
        _, xx = np.indices(truth.shape[1:])
        labels[(labels == 2) & (xx >= 40)[None, :, :]] = 0
        labels[:24][labels[:24] == 2] = 0
        fused, details = fuse_renal_arrays(w, local, z, labels, affine, volume=ct)
        self.assertEqual(details["ct_preferred_local_directions"], (-1,))
        np.testing.assert_array_equal(fused[:z], local[:z])
        shortened = local.copy()
        shortened[:25] = 0
        _, details = fuse_renal_arrays(w, shortened, z, labels, affine, volume=ct)
        self.assertTrue(details["used_prior"])
        self.assertEqual(details["ct_preferred_local_directions"], ())
        flat = ct.copy()
        flat[:24] = 27
        _, details = fuse_renal_arrays(w, local, z, labels, affine, volume=flat)
        self.assertEqual(details["ct_preferred_local_directions"], ())

    def test_review_locates_first_unsupported_source_plane_and_respects_manual_barrier(self):
        ct, w, local, z, labels, affine, truth, other = _renal_phantom("cap_true")
        fused, details = fuse_renal_arrays(w, local, z, labels, affine, volume=ct)
        self.assertFalse(any(r["direction"] == 1 for r in details["terminal_review"]))
        yy, xx = np.ogrid[: fused.shape[1], : fused.shape[2]]
        local = local.copy()
        for k in (40, 41, 42, 43, 44):
            local[k][(yy - 58) ** 2 + (xx - 55) ** 2 < 23**2] = 17
        fused[44:] = 0
        hint = next(
            r for r in renal_terminal_reviews(w, local, fused, z, affine) if r["direction"] == 1
        )
        self.assertEqual((hint["first_z0"], hint["last_z0"], hint["focus_z0"]), (40, 45, 44))
        self.assertEqual(hint["reason"], "local_model_divergence")
        w[44, 15, 15] = 17
        self.assertFalse(
            any(r["direction"] == 1 for r in renal_terminal_reviews(w, local, fused, z, affine))
        )
