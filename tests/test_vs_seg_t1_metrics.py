from __future__ import annotations

import unittest

import numpy as np

from experiments.vs_seg_t1_metrics import compute_binary_segmentation_metrics


def _affine(spacing_xyz=(1.0, 1.0, 1.0)):
    affine = np.eye(4, dtype=np.float64)
    affine[:3, :3] = np.diag(spacing_xyz)
    return affine


class VSSegT1MetricsTests(unittest.TestCase):
    def test_identical_masks_have_perfect_dice_and_zero_physical_hd95(self):
        mask = np.zeros((7, 8, 9), dtype=np.uint8)
        mask[2:5, 3:6, 4:7] = 1

        result = compute_binary_segmentation_metrics(
            mask, mask.copy(), prediction_affine_lps=_affine((0.5, 0.7, 1.5)),
            reference_affine_lps=_affine((0.5, 0.7, 1.5)))

        self.assertEqual(result["dice"], 1.0)
        self.assertEqual(result["hd95_mm"], 0.0)
        self.assertEqual(result["distance_status"], "defined")
        self.assertTrue(result["mask_overlap_detected"])
        self.assertEqual(result["prediction_false_positive_components_26"], 0)

    def test_hd95_uses_xyz_affine_for_zyx_mask_axis_order(self):
        reference = np.zeros((5, 5, 5), dtype=np.uint8)
        prediction = np.zeros_like(reference)
        reference[2, 2, 1] = 1
        prediction[2, 2, 2] = 1  # one x-voxel step; x spacing is 2.5 mm
        affine = _affine((2.5, 1.25, 4.0))

        result = compute_binary_segmentation_metrics(
            prediction, reference, prediction_affine_lps=affine,
            reference_affine_lps=affine.copy())

        self.assertEqual(result["dice"], 0.0)
        self.assertEqual(result["hd95_mm"], 2.5)
        self.assertFalse(result["mask_overlap_detected"])
        self.assertEqual(result["prediction_false_positive_components_26"], 1)

    def test_26_connected_prediction_components_and_overlap_are_reported(self):
        reference = np.zeros((8, 8, 8), dtype=np.uint8)
        prediction = np.zeros_like(reference)
        reference[2, 2, 2] = 1
        prediction[2, 2, 2] = 1
        prediction[3, 3, 3] = 1  # diagonal contact is one 26-connected component
        prediction[7, 7, 7] = 1  # a separate component outside the reference

        result = compute_binary_segmentation_metrics(
            prediction, reference, prediction_affine_lps=_affine(),
            reference_affine_lps=_affine())

        self.assertEqual(result["prediction_components_26"], 2)
        self.assertEqual(result["prediction_components_overlapping_reference_26"], 1)
        self.assertEqual(result["prediction_false_positive_components_26"], 1)
        self.assertEqual(result["reference_components_overlapping_prediction_26"], 1)

    def test_empty_mask_conventions_are_explicit(self):
        empty = np.zeros((3, 3, 3), dtype=np.uint8)
        positive = empty.copy()
        positive[1, 1, 1] = 1

        both_empty = compute_binary_segmentation_metrics(
            empty, empty, prediction_affine_lps=_affine(), reference_affine_lps=_affine())
        one_empty = compute_binary_segmentation_metrics(
            empty, positive, prediction_affine_lps=_affine(), reference_affine_lps=_affine())

        self.assertEqual(both_empty["dice"], 1.0)
        self.assertIsNone(both_empty["hd95_mm"])
        self.assertEqual(both_empty["distance_status"], "both_empty")
        self.assertEqual(one_empty["dice"], 0.0)
        self.assertIsNone(one_empty["hd95_mm"])
        self.assertEqual(one_empty["distance_status"], "one_empty")
        self.assertEqual(one_empty["reference_components_26"], 1)
        self.assertEqual(one_empty["reference_components_overlapping_prediction_26"], 0)
        self.assertEqual(
            one_empty["reference_components_not_overlapping_prediction_26"], 1)

    def test_mismatched_grid_geometry_is_rejected_without_resampling(self):
        mask = np.zeros((3, 3, 3), dtype=np.uint8)
        shifted_affine = _affine()
        shifted_affine[0, 3] = 0.01

        with self.assertRaisesRegex(ValueError, "same source grid"):
            compute_binary_segmentation_metrics(
                mask, mask, prediction_affine_lps=_affine(),
                reference_affine_lps=shifted_affine)

    def test_bad_shapes_values_and_affines_are_rejected(self):
        mask = np.zeros((3, 3, 3), dtype=np.uint8)
        nonbinary = mask.astype(np.float32)
        nonbinary[0, 0, 0] = 0.5
        singular = _affine()
        singular[2, 2] = 0.0

        with self.assertRaisesRegex(ValueError, "identical source-grid shapes"):
            compute_binary_segmentation_metrics(
                mask, mask[1:], prediction_affine_lps=_affine(),
                reference_affine_lps=_affine())
        with self.assertRaisesRegex(ValueError, "binary values"):
            compute_binary_segmentation_metrics(
                nonbinary, mask, prediction_affine_lps=_affine(),
                reference_affine_lps=_affine())
        with self.assertRaisesRegex(ValueError, "invertible"):
            compute_binary_segmentation_metrics(
                mask, mask, prediction_affine_lps=singular,
                reference_affine_lps=singular)


if __name__ == "__main__":
    unittest.main()
