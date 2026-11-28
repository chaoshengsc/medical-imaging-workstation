"""Native CT terminal proposals remain explicit and reversible."""

import unittest

import numpy as np


class RenalOptionalCapTests(unittest.TestCase):
    def volumes(self, areas, start_organ, markers=None, reverse=False):
        from workstation_ui.renal_refinement import _supported_terminal_proposals

        z = 2
        yy, xx = np.indices((39, 41))
        order = np.argsort(((yy - 18.1) ** 2 + (xx - 19.2) ** 2).reshape(-1))
        n = 4 + len(areas)
        fused = np.zeros((n, 39, 41), np.uint8)
        original = np.zeros_like(fused)
        labels = np.zeros_like(fused)
        for offset, size in enumerate(areas):
            fused[z + offset].flat[order[:size]] = 17
        original[z - 1].flat[order[:450]] = 17
        fused[z - 1] = original[z - 1]
        labels[z].flat[order[:start_organ]] = 2
        for offset, size in (markers or {}).items():
            labels[z + offset].flat[order[:size]] = 2
        extended = tuple(range(z + 1, z + len(areas)))
        seed = z - 1
        if reverse:
            original = original[::-1].copy()
            labels = labels[::-1].copy()
            fused = fused[::-1].copy()
            seed = n - 1 - seed
            extended = tuple(n - 1 - k for k in extended)
        before = fused.copy()
        selected, optional = _supported_terminal_proposals(
            fused, original, seed, labels, 2, extended, (0.65, 0.7, 3.75)
        )
        after = fused.copy()
        for k, plane in optional:
            self.assertFalse(fused[k].any())
            self.assertFalse(np.shares_memory(fused, plane))
            self.assertEqual(plane.shape, original.shape[1:])
            self.assertEqual(plane.dtype, np.uint8)
            after[k] = plane
        np.testing.assert_array_equal(before, after)
        return (
            [k for k in extended if k in selected],
            [k for k in extended if k in dict(optional)],
            list(extended),
        )

    def test_indistinguishable_single_native_sections_must_remain_reviewable(self):
        for sizes, overlap in (([319, 66], 287), ([239, 71], 205)):
            kept, optional, all_layers = self.volumes(sizes, overlap)
            self.assertEqual(kept, [])
            self.assertEqual(optional, all_layers)

    def test_three_unanchored_tip_sections_do_not_vouch_for_each_other(self):
        for reverse in (False, True):
            kept, optional, all_layers = self.volumes([70, 55, 31, 18], 66, reverse=reverse)
            self.assertEqual(kept, all_layers[:1])
            self.assertEqual(optional, all_layers[1:])

    def test_hypointense_cap_with_spatially_matching_island_remains_selected(self):
        kept, optional, all_layers = self.volumes([1100, 666, 75], 1000, {1: 12})
        self.assertEqual(kept, all_layers)
        self.assertFalse(optional)
        kept, optional, all_layers = self.volumes([70, 55, 31], 67, {1: 4, 2: 4})
        self.assertEqual(kept, all_layers[:1])
        self.assertEqual(optional, all_layers[1:])
