"""Source-grid regression controls for CT-supported renal pole refinement."""

import unittest
from unittest.mock import patch

import numpy as np
from scipy import ndimage as ndi

from workstation_ui.renal_terminal_branch import (
    _proximal_tissue_margin,
    _refine_branch_rims,
    discover_renal_branch_planes,
)
from workstation_ui.renal_terminal_lobe import terminal_branch_additions
from workstation_ui.renal_tracking import fuse_renal_arrays, renal_terminal_reviews
from workstation_ui.renal_visible_section import resolved_superior_sections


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
    def test_right_renal_relabel_requires_two_source_anchors_and_native_ct_support(self):
        from workstation_ui.renal_prior_switch import retagged_mass_additions

        y, x = np.ogrid[:120, :120]
        mass = (y - 60) ** 2 + (x - 43) ** 2 <= 16 ** 2
        kidney = (y - 60) ** 2 + (x - 72) ** 2 <= 18 ** 2
        volume = np.full((10, 120, 120), 116, np.float32)
        volume[:, :53, :57] = -95
        volume[:, mass] = 65
        volume[:, kidney] = 140
        default = np.broadcast_to(kidney, volume.shape).copy()
        default[:7] |= mass
        labels = np.where(default, 2, 5).astype(np.uint8)
        labels[volume < 0] = 0

        cases = {
            "matched": [7, 8, 9],
            "second_plane_manual": [7],
            "first_plane_manual": [],
            "one_source_anchor": [],
            "nonfinite_source": [],
            "nonfinite_upstream": [],
            "native_crop": [],
            "liver_attenuation": [],
            "left_side": [],
            "other_label": [],
            "air_inside": [7, 8, 9],
            "connected_fat_inside": [7, 8, 9],
        }
        for case, expected in cases.items():
            with self.subTest(case=case):
                image, organs = volume.copy(), labels.copy()
                occupied = np.zeros(len(image), bool)
                excluded = np.zeros(mass.shape, bool)
                if case == "air_inside":
                    excluded = (y - 60) ** 2 + (x - 43) ** 2 <= 4 ** 2
                    image[7:, excluded] = -950
                elif case == "connected_fat_inside":
                    excluded = (y >= 39) & (y <= 59) & (x >= 37) & (x <= 41)
                    image[7:, excluded] = -105
                elif case == "second_plane_manual":
                    occupied[8] = True
                elif case == "first_plane_manual":
                    occupied[7] = True
                elif case == "one_source_anchor":
                    organs[5, mass & ~kidney] = 5
                elif case == "nonfinite_source":
                    image[7, 60, 43] = np.nan
                elif case == "nonfinite_upstream":
                    image[5, 56, 62] = np.inf
                elif case == "liver_attenuation":
                    image[7:, mass] = 116
                elif case == "other_label":
                    organs[7:, mass & ~kidney] = 3

                region = np.s_[:, :, 27:] if case == "native_crop" else np.s_[:, :, :]
                before = default.copy()
                added = retagged_mass_additions(
                    image[region], default[region], organs[region], 3 if case == "left_side" else 2,
                    (1., 1.), 5., occupied,
                )
                np.testing.assert_array_equal(default, before)
                self.assertEqual([k for k, _ in added], expected)
                for k, plane in added:
                    self.assertFalse((plane & default[k]).any())
                    self.assertFalse((plane & excluded).any())
                    reference = mass & ~kidney & ~excluded
                    self.assertGreater(np.count_nonzero(plane & reference), 0.75 * reference.sum())
                    self.assertLessEqual(np.count_nonzero(plane & ~mass), 0.05 * plane.sum())

    def test_renal_relabel_keeps_negative_hu_tissue_next_to_resolved_fat(self):
        from workstation_ui.renal_prior_switch import _unsupported_low_attenuation

        hu = np.full((32, 32), 45, dtype=np.float32)
        hu[4:13, 4:8] = -115
        hu[4:13, 8:12] = -70
        hu[4:13, 12:17] = -49
        hu[17, 18] = -110  # isolated noise
        hu[18, 19] = -950  # native gas even at one pixel
        excluded = _unsupported_low_attenuation(hu, 0.5)
        self.assertTrue(excluded[4:13, 4:12].all())
        self.assertFalse(excluded[4:13, 12:17].any())
        self.assertFalse(excluded[17, 18])
        self.assertTrue(excluded[18, 19])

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

    def test_visible_superior_section_needs_acquired_boundary_and_two_distal_views(self):
        y, x = np.ogrid[:112, :128]
        original_plane = None
        for case in ("bounded", "vessel", "opposite", "field_edge", "manual_plane",
                     "manual_distal", "source_ends", "reserved", "reversed"):
            with self.subTest(case=case):
                cx = 7 if case == "field_edge" else 60
                radial = (y - 52)**2 + (x - cx)**2
                preceding = radial <= 18**2
                contour = radial <= 6**2
                truth = radial <= 12**2
                fused = np.zeros((10, *truth.shape), np.uint8)
                fused[3:6, preceding] = 7
                fused[6, contour] = 7
                manual = np.zeros_like(fused)
                manual[3] = fused[3]
                labels = np.zeros_like(fused)
                labels[3:6, preceding] = 2
                labels[6, truth] = 2
                local = fused.copy()
                local[6, truth] = 7
                hu = np.full(fused.shape, -100, np.float32)
                hu[3:6, preceding] = 100
                hu[6, truth] = 100
                if case == "vessel":
                    hu[7:9, truth] = 100
                if case == "opposite":
                    labels[6, truth & ~contour] = 3
                if case in ("manual_plane", "manual_distal"):
                    index = 6 if case == "manual_plane" else 8
                    manual[index, 52:55, 60:63] = 3
                    fused[index] = manual[index]
                affine = np.diag([.8, 1., 5., 1.])
                seed = 3
                if case == "reversed":
                    affine[2, 2] = -5
                    affine[2, 3] = 5 * (len(fused) - 1)
                    seed = len(fused) - 1 - seed
                    hu, manual, fused, local, labels = (v[::-1] for v in (hu, manual, fused, local, labels))
                elif case == "source_ends":
                    hu, manual, fused, local, labels = (v[:8] for v in (hu, manual, fused, local, labels))
                original_manual = manual.copy()
                original_fused = fused.copy()
                got = resolved_superior_sections(
                    hu, manual, fused, local, labels, seed, affine, 2,
                    reserved=(5,) if case == "reserved" else (),
                )
                np.testing.assert_array_equal(manual, original_manual)
                np.testing.assert_array_equal(fused, original_fused)
                if case not in ("bounded", "reversed"):
                    self.assertEqual(got, ())
                    continue
                (k, plane), = got
                self.assertEqual(k, 6 if case == "bounded" else 3)
                self.assertGreater(np.count_nonzero((plane != 0) & (fused[k] == 0)), 250)
                self.assertFalse(((plane != 0) & ~truth).any())
                np.testing.assert_array_equal(plane[contour], fused[k, contour])
                if case == "bounded":
                    original_plane = plane
                else:
                    np.testing.assert_array_equal(plane, original_plane)

    def test_disconnected_ipsilateral_lobe_requires_native_support_without_adding_layers(self):
        y, x = np.ogrid[:96, :120]
        main = (y - 43)**2 + (x - 34)**2 <= 12**2
        for case in ("positive", "one_distal_competitor", "unlabelled_distal_tissue",
                     "proximal_not_distinct", "insufficient_proximal_background",
                     "background_fat_in_proximal_projection", "missing_proximal_label", "mismatched_proximal_support",
                     "both_distal_competitor", "missing_distal_context", "opposite", "persistent", "manual",
                     "new_slice", "no_proximal_support", "field_edge", "invalid_hu", "unknown_side"):
            with self.subTest(case=case):
                cx = 6 if case == "field_edge" else 69
                radial = (y - 43)**2 + (x - cx)**2
                lobe, reference = radial <= 10**2, radial <= 6**2
                ct = np.full((10, *main.shape), -90, dtype=np.float32)
                result = np.zeros(ct.shape, dtype=np.uint8)
                labels = np.zeros_like(result)
                result[2:7, main] = 7
                ct[2:7, main] = 165
                labels[2:7, main] = 2
                result[3:6, lobe] = 7
                ct[3:6, lobe] = 120
                labels[3:6, lobe] = 2
                ct[6:8, reference] = 55
                occupied = np.zeros(len(ct), dtype=bool)
                if case == "opposite":
                    labels[6, reference] = 3
                elif case == "persistent":
                    ct[6, reference] = 120
                elif case == "manual":
                    occupied[6] = True
                elif case == "new_slice":
                    result[6] = 0
                elif case == "no_proximal_support":
                    labels[4, lobe] = 0
                elif case == "invalid_hu":
                    ct[6, 43, cx] = np.nan
                elif case == "proximal_not_distinct":
                    ct[4, lobe] = 165
                elif case == "insufficient_proximal_background":
                    labels[3, main] = 0
                elif case == "background_fat_in_proximal_projection":
                    result[3, lobe] = 0
                    ct[3, lobe] = -90
                elif case == "missing_proximal_label":
                    labels[3, lobe] = 0
                elif case == "mismatched_proximal_support":
                    result[3, lobe & (x < cx)] = 0
                    labels[3, lobe & (x >= cx)] = 0
                elif case in ("both_distal_competitor", "one_distal_competitor", "unlabelled_distal_tissue"):
                    ct[7:9, reference] = 180
                    if case != "unlabelled_distal_tissue":
                        labels[7, reference] = 5
                    if case == "both_distal_competitor":
                        labels[8, reference] = 5
                elif case == "missing_distal_context":
                    ct, result, labels, occupied = (v[:8] for v in (ct, result, labels, occupied))
                expected = result.copy()
                added = terminal_branch_additions(
                    ct, result, labels, 1 if case == "unknown_side" else 2, (1., 1.), 3., occupied,
                )
                np.testing.assert_array_equal(result, expected)
                if case in ("positive", "one_distal_competitor", "unlabelled_distal_tissue"):
                    (z, mask), = added
                    self.assertEqual(z, 6)
                    self.assertGreater(np.count_nonzero(mask & reference), 70)
                    self.assertFalse((mask & ~reference).any())
                    self.assertFalse((mask & (result[z] != 0)).any())
                else:
                    self.assertEqual(added, [])

    def test_low_overlap_lobe_refinement_needs_bounded_ct_and_verified_renal_contact(self):
        from workstation_ui.renal_hypodense_lobe import dark_renal_lobe

        y, x = np.ogrid[:118, :152]
        shape = (33, 118, 152)
        liver = (y >= 18) & (y <= 100) & (x >= 55) & (x <= 139)
        cortex = (y - 46)**2 + (x - 58)**2 <= 12**2
        local = np.zeros(shape, dtype=np.uint8)
        labels = np.zeros(shape, dtype=np.uint8)
        labels[:, liver] = 5
        ct = np.full(shape, -75, dtype=np.float32)
        ct[:, liver] = 120
        seed = 13
        for k in range(len(ct)):
            radius_sq = 21**2 * max(0., 1 - ((k - seed) / 11)**2)
            lobe = (((y - 59) / 1.02)**2 + (x - 77)**2 <= radius_sq) & (radius_sq > 0)
            if 3 <= k <= 22:
                labels[k, cortex] = 2
                ct[k, cortex] = 85
            ct[k, lobe & liver] = 41
            if 3 <= k <= 21:
                local[k, cortex | lobe] = 17
            if 18 <= k <= 28:
                spill = liver & ((y - 59)**2 + (x - 83)**2 <= 29**2)
                local[k, spill] = 17
            if k == seed:
                local[k] = 0
                local[k, lobe] = 17
        manual = np.zeros_like(local)
        manual[seed] = local[seed]
        affine = np.diag([1., 1., 5., 1.])
        before = local.copy()
        corrected, evidence = fuse_renal_arrays(manual, local, seed, labels, affine, volume=ct)
        self.assertTrue(evidence["ct_attached_low_density_lobe_z0"])
        self.assertLess(np.flatnonzero(corrected.any(axis=(1, 2)))[-1], 25)
        self.assertFalse(corrected[25:].any())
        np.testing.assert_array_equal(corrected[seed], manual[seed])
        np.testing.assert_array_equal(local, before)

        for scenario in ("weak_contrast", "wrong_adjacent_organ", "no_same_side_support", "acquisition_ends"):
            with self.subTest(scenario=scenario):
                hu, names, working, tracked = ct.copy(), labels.copy(), manual, local
                if scenario == "weak_contrast":
                    hu[names == 5] = 115
                elif scenario == "wrong_adjacent_organ":
                    names[names == 5] = 1
                elif scenario == "no_same_side_support":
                    names[names == 2] = 0
                else:
                    hu, names, working, tracked = (array[:19] for array in (hu, names, working, tracked))
                self.assertEqual(dark_renal_lobe(hu, working, tracked, names, seed, affine), ())
        locked = manual.copy()
        locked[22] = local[22]
        for k, _ in dark_renal_lobe(ct, locked, local, labels, seed, affine):
            self.assertNotEqual(k, seed)
            self.assertLess(k, 22)

    def test_low_overlap_lobe_does_not_expand_across_native_fat_cleft(self):
        from workstation_ui.renal_hypodense_lobe import dark_renal_lobe

        y, x = np.ogrid[:128, :160]
        cortex_distance = np.hypot(y - 58, x - 52)
        cortex = cortex_distance <= 11
        fat_cleft = (cortex_distance > 11) & (cortex_distance <= 16)
        liver = (y >= 16) & (y <= 110) & (x >= 49) & (x <= 148)
        volume = np.full((33, 128, 160), -80, np.float32)
        volume[:, liver] = 118
        labels = np.zeros(volume.shape, np.uint8)
        labels[:, liver] = 5
        local = np.zeros_like(labels)
        seed = 13
        for k in range(4, 24):
            radius_sq = 24 ** 2 * max(0., 1 - ((k - seed) / 11) ** 2)
            separate_focus = (y - 85) ** 2 + (x - 80) ** 2 <= radius_sq
            labels[k, cortex] = 2
            volume[k, cortex] = 90
            volume[k, separate_focus] = 34
            # Deliberately start with a local path that has drifted into the liver focus.
            local[k, cortex | (separate_focus & (x < 84))] = 17
        volume[:, fat_cleft] = -90
        working = np.zeros_like(local)
        working[seed, (y - 58) ** 2 + (x - 66) ** 2 <= 13 ** 2] = 17
        local[seed] = working[seed]
        before = local.copy()

        changes = dark_renal_lobe(volume, working, local, labels, seed, np.diag([1., 1., 5., 1.]))
        self.assertEqual(changes, ())
        np.testing.assert_array_equal(local, before)

    def test_low_density_reconciliation_preserves_stable_manual_tissue_within_a_large_trim(self):
        from workstation_ui.renal_hypodense_lobe import _supported_removals

        box = np.s_[10:16, 3:31, 6:34]
        seed_index, proposed_index = 1, 3
        seed = np.zeros((28, 28), bool)
        seed[4:24, 4:24] = True
        removed = np.zeros_like(seed)
        removed[6:22, 6:22] = True
        retained_tissue = np.zeros_like(seed)
        retained_tissue[8:16, 8:16] = True
        old = np.broadcast_to(seed, (6, *seed.shape)).copy()
        replacement = np.zeros((35, 42), np.uint8)
        replacement[box[1:]] = (seed & ~removed).astype(np.uint8) * 17
        changes = ((box[0].start + proposed_index, replacement),)
        references = np.full(len(old), 120.)

        for name, accepted in (("confirmed_transition", True), ("confirmed_fat", True),
                               ("stable_region", False), ("stable_high_enhancement", False),
                               ("single_plane", False), ("wrong_neighbor", False)):
            with self.subTest(name=name):
                image = np.full(old.shape, 55., dtype=np.float32)
                neighbor = np.ones(old.shape, bool)
                image[proposed_index:proposed_index + 2, removed] = 120
                if name == "confirmed_fat":
                    image[proposed_index:proposed_index + 2, removed] = -85
                elif name == "stable_region":
                    image[proposed_index:proposed_index + 2, retained_tissue] = 55
                elif name == "stable_high_enhancement":
                    image[:, 8:18, 8:20] = 155
                elif name == "single_plane":
                    image[proposed_index + 1, removed] = 55
                elif name == "wrong_neighbor":
                    neighbor[:, removed] = False
                self.assertEqual(_supported_removals(
                    changes, old, seed, seed_index, box, image, neighbor, references, 1.,
                ), accepted)

    def test_native_enhancing_focus_survives_partial_trim_only_with_a_continuous_path(self):
        from workstation_ui.renal_hypodense_lobe import _supported_removals

        box = np.s_[10:25, 4:40, 6:42]
        seed_index, proposed = 1, 12
        y, x = np.ogrid[:36, :36]
        seed = (y >= 4) & (y < 32) & (x >= 4) & (x < 32)
        cut = (y >= 5) & (y < 31) & (x >= 18) & (x < 31)
        old = np.broadcast_to(seed, (15, *seed.shape))
        source = old.astype(np.uint8) * 17
        reference = np.full(len(old), 120.)
        smoothed = np.full(old.shape, 55., dtype=np.float32)
        smoothed[proposed:proposed + 2, cut] = 120
        neighbor = np.ones(old.shape, bool)

        for radius, continuous in ((4, True), (5, True), (7, True), (4, False)):
            with self.subTest(radius=radius, continuous=continuous):
                focus = (y - 17) ** 2 + (x - 17) ** 2 <= radius ** 2
                native = smoothed.copy()
                native[:, focus] = 185
                if not continuous:
                    native[seed_index + 1:seed_index + 10, focus] = 120
                replacement = np.zeros((44, 46), np.uint8)
                replacement[box[1:]] = (seed & ~cut).astype(np.uint8) * 17
                self.assertTrue(_supported_removals(
                    ((box[0].start + proposed, replacement),), old, seed, seed_index,
                    box, smoothed, neighbor, reference, 1., native=native, source=source,
                ))
                expected = seed & ~cut
                if continuous:
                    expected |= focus
                np.testing.assert_array_equal(replacement[box[1:]] == 17, expected)
                np.testing.assert_array_equal(source[proposed] != 0, seed)

    def test_unmatched_seed_neighboring_organ_trim_needs_same_side_and_native_ct_support(self):
        y, x = np.ogrid[:92, :140]
        reference = np.zeros((18, 92, 140), dtype=bool)
        path = reference.copy()
        labels = np.zeros(reference.shape, dtype=np.uint8)
        ct = np.full(reference.shape, 35, dtype=np.float32)
        mass = (y - 46)**2 + (x - 73)**2
        spleen = (y >= 25) & (y <= 65) & (x >= 84) & (x <= 133)
        other_kidney = (y - 46)**2 + (x - 34)**2 <= 10**2
        for z in range(len(reference)):
            radius = 13 if z <= 8 else max(0, 13 - 2 * (z - 8))
            reference[z] = (mass <= radius**2) & (radius > 0)
            path[z] = reference[z]
            if z >= 8:
                path[z] |= spleen & (x <= min(122, 85 + 5 * (z - 8)))
                path[z] |= (x >= 73) & (x <= 85) & (np.abs(y - 46) <= 4)
            if 2 < z < 8:
                labels[z, mass <= 12**2] = 3
            labels[z, spleen] = 1
            labels[z, other_kidney] = 2
            ct[z, reference[z]] = 100
            ct[z, spleen] = 125
        seed_index = 2
        manual = np.zeros_like(labels)
        manual[seed_index, reference[seed_index]] = 17
        local = path.astype(np.uint8) * 17
        affine = np.diag([.8, 1., 4., 1.])
        optional = []
        trimmed, info = fuse_renal_arrays(
            manual, local, seed_index, labels, affine, volume=ct, optional_cap_planes=optional,
        )
        self.assertTrue(info["used_prior"])
        self.assertEqual(info["reason"], "low_or_ambiguous_seed_overlap")
        self.assertTrue(info["ct_competing_organ_trim_z0"])
        self.assertTrue((trimmed[reference] != 0).all())
        self.assertFalse(((trimmed != 0) & ~path).any())
        self.assertLess(np.count_nonzero((trimmed != 0) & ~reference), .30 * np.count_nonzero(path & ~reference))
        np.testing.assert_array_equal(trimmed[seed_index], manual[seed_index])
        for k, plane in optional:
            self.assertFalse(trimmed[k].any())
            self.assertFalse((plane.astype(bool) & ~path[k]).any())

        for case in ("no_competitor", "inconsistent_ct", "transient_label", "ambiguous_side"):
            with self.subTest(case=case):
                organs, hu = labels.copy(), ct.copy()
                if case == "no_competitor":
                    organs[organs == 1] = 0
                elif case == "inconsistent_ct":
                    hu[path & (organs == 1)] = 30
                elif case == "transient_label":
                    organs[10:][organs[10:] == 1] = 0
                else:
                    organs[3:8, 35:56, 67:73] = 2
                unchanged, evidence = fuse_renal_arrays(manual, local, seed_index, organs, affine, volume=hu)
                self.assertFalse(evidence.get("ct_competing_organ_trim_z0"))
                np.testing.assert_array_equal(unchanged, local)

        second_manual = manual.copy()
        second_manual[9] = local[9]
        barrier, _ = fuse_renal_arrays(second_manual, local, seed_index, labels, affine, volume=ct)
        np.testing.assert_array_equal(barrier[9:], local[9:])
        reversed_affine = affine.copy()
        reversed_affine[2, 2] = -4
        reversed_affine[2, 3] = 4 * (len(ct) - 1)
        reverse_index = len(ct) - seed_index - 1
        unsupported, evidence = fuse_renal_arrays(
            manual[::-1], local[::-1], reverse_index, labels[::-1], reversed_affine, volume=ct[::-1],
        )
        self.assertEqual(evidence["reason"], "model_orientation")
        np.testing.assert_array_equal(unsupported, local[::-1])

        from workstation_ui.renal_refinement import _restrict_organ_takeover

        reversed_changes, _ = _restrict_organ_takeover(
            ct[::-1], manual[::-1], local[::-1], labels[::-1], reverse_index, reversed_affine,
        )
        reverse = local[::-1].copy()
        for index, plane in reversed_changes:
            reverse[index] = plane
        np.testing.assert_array_equal(reverse[::-1], trimmed)

        def canceled(_):
            raise InterruptedError

        with self.assertRaises(InterruptedError):
            fuse_renal_arrays(manual, local, seed_index, labels, affine, volume=ct, progress=canceled)

    def test_bright_superior_core_requires_fading_on_both_distal_images(self):
        y, x = np.ogrid[:112, :128]
        radial = (y - 52)**2 + (x - 60)**2
        prior, contour, reference = radial <= 16**2, radial <= 8**2, radial <= 10**2
        fused = np.zeros((10, *contour.shape), dtype=np.uint8)
        fused[3:6, prior] = 7
        fused[6, contour] = 7
        working = np.zeros_like(fused)
        working[3] = fused[3]
        local = fused.copy()  # local tracking missed the target's outer core
        organs = np.zeros_like(fused)
        organs[3:6, prior] = 2
        organs[6, reference] = 2
        affine = np.diag([.8, 1., 5., 1.])
        for first, second in ((20, 0), (112, 112), (20, 112), (112, 20)):
            with self.subTest(distal_hu=(first, second)):
                ct = np.full(fused.shape, -100, dtype=np.float32)
                ct[3:6, prior] = 125
                ct[6, reference] = 125
                ct[7, reference] = first
                ct[8, reference] = second
                result = resolved_superior_sections(ct, working, fused, local, organs, 3, affine, 2)
                if first == 20 and second == 0:
                    (z, plane), = result
                    self.assertEqual(z, 6)
                    added = (plane != 0) & ~contour
                    self.assertEqual(np.count_nonzero(added & reference), 92)
                    self.assertFalse((added & ~reference).any())
                    np.testing.assert_array_equal(plane[contour], fused[z, contour])
                else:
                    self.assertEqual(result, ())

    def test_branch_rim_uses_the_current_native_boundary_before_the_smaller_successor(self):
        y, x = np.indices((100, 114)) * .75
        first = ((y - 40) / 12)**2 + ((x - 41) / 10)**2 <= 1
        second = ((y - 40) / 8)**2 + ((x - 41) / 7)**2 <= 1
        old = [
            (first & (x <= 48)) | (((y - 39) / 4)**2 + ((x - 31) / 3)**2 <= 1),
            (second & (y <= 46)) | (((y - 40) / 4)**2 + ((x - 48) / 3)**2 <= 1),
        ]
        hu = np.full((11, *first.shape), 55, np.float32)
        hu[:5, first] = 92
        hu[4, first] = 89
        hu[5, second] = 119
        hu[6, second] = 141
        hu[7:, second] = 53
        labels = np.zeros(hu.shape, np.uint8)
        spacing = np.array([.75, .75])
        center = np.array([40., 27.]) / spacing
        result = _refine_branch_rims(hu, labels, 4, 1, center, spacing, old, 2, 1)
        true_before = sum(np.count_nonzero(m & ref) for m, ref in zip(old, (first, second), strict=True))
        true_after = sum(np.count_nonzero(m & ref) for m, ref in zip(result, (first, second), strict=True))
        false_before = sum(np.count_nonzero(m & ~ref) for m, ref in zip(old, (first, second), strict=True))
        false_after = sum(np.count_nonzero(m & ~ref) for m, ref in zip(result, (first, second), strict=True))
        self.assertGreater(true_after, true_before)
        self.assertLess(false_after, false_before)
        reversed_result = _refine_branch_rims(hu[::-1], labels[::-1], 6, -1, center, spacing, old, 2, 1)
        for expected, reversed_plane in zip(result, reversed_result, strict=True):
            np.testing.assert_array_equal(expected, reversed_plane)
        for j, (base, revised) in enumerate(zip(old, result, strict=True)):
            labels[4 + j, revised & ~base] = 3
        safe = _refine_branch_rims(hu, labels, 4, 1, center, spacing, old, 2, 1)
        for j, (base, revised) in enumerate(zip(old, safe, strict=True)):
            self.assertFalse((revised & ~base & (labels[4 + j] == 3)).any())
        clipped = _refine_branch_rims(hu[:6], labels[:6], 4, 1, center, spacing, old, 2, 1)
        for base, revised in zip(old, clipped, strict=True):
            np.testing.assert_array_equal(revised, base)

    def test_terminal_texture_never_defaults_and_protects_unsupported_orientation_and_existing_layers(self):
        target_method = "workstation_ui.renal_terminal_texture.terminal_texture_additions"
        for scenario in ("native", "reversed", "manual", "reserved", "acquisition_edge"):
            with self.subTest(scenario=scenario):
                phantom = "cap_true" if scenario == "reserved" else "basic"
                ct, working, local, z, labels, affine, _, _ = _renal_phantom(phantom)
                reserved = []
                with patch(target_method, return_value=()):
                    baseline, _ = fuse_renal_arrays(
                        working, local, z, labels, affine, volume=ct, optional_cap_planes=reserved,
                    )
                tip = int(np.flatnonzero(baseline.any(axis=(1, 2)))[-1])
                target = reserved[0][0] if scenario == "reserved" else tip + 1
                candidate = np.zeros(baseline.shape[1:], dtype=bool)
                candidate[24:29, 34:41] = True
                if scenario == "manual":
                    working[target, 35:40, 34:41] = 17
                    local[target] = working[target]
                elif scenario == "acquisition_edge":
                    candidate[28, 0] = True
                elif scenario == "reversed":
                    ct, working, local, labels = (a[::-1].copy() for a in (ct, working, local, labels))
                    z = len(ct) - 1 - z
                    affine = affine.copy()
                    affine[2, 2] *= -1
                offered = []
                with patch(target_method, return_value=((target, candidate),)) as texture:
                    default, info = fuse_renal_arrays(
                        working, local, z, labels, affine, volume=ct, optional_cap_planes=offered,
                    )
                np.testing.assert_array_equal(default[z], working[z])
                if scenario == "reversed":
                    texture.assert_not_called()
                    self.assertFalse(info["used_prior"])
                    self.assertFalse(offered)
                    np.testing.assert_array_equal(default, local)
                    continue
                texture.assert_called_once()
                if scenario != "manual":
                    np.testing.assert_array_equal(default, baseline)
                if scenario == "native":
                    self.assertEqual(info["ct_terminal_texture_optional_z0"], (target,))
                    self.assertFalse(default[target].any())
                    np.testing.assert_array_equal(dict(offered)[target] == 17, candidate)
                else:
                    self.assertFalse(info["ct_terminal_texture_optional_z0"])
                    self.assertEqual(len(offered), len(reserved))
                    if scenario == "manual":
                        self.assertTrue(texture.call_args.args[-1][target])
                        np.testing.assert_array_equal(default[target], working[target])
                    if scenario == "reserved":
                        np.testing.assert_array_equal(dict(offered)[target], reserved[0][1])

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
