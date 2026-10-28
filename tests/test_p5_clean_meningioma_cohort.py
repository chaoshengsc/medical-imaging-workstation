"""Synthetic checks for the isolated meningioma training cohort."""

import unittest

from p5_data_pipeline import QUARANTINED_EVALUATION_BRATS
from p5_prep_meningioma15 import TRAINING_MENINGIOMA_CASES, validate_training_cases


class TestCleanMeningiomaCohort(unittest.TestCase):
    @staticmethod
    def archive_members(cases):
        return {
            f"BraTS-MEN-RT-Train-v2/{case}/{case}_{suffix}.nii.gz"
            for case in cases
            for suffix in ("t1c", "gtv")
        }

    def test_training_cases_are_paired_and_disjoint_from_evaluation(self):
        cases = TRAINING_MENINGIOMA_CASES
        self.assertEqual(len(cases), 15)
        self.assertFalse(set(cases).intersection(QUARANTINED_EVALUATION_BRATS))
        validate_training_cases(cases, self.archive_members(cases))

    def test_evaluation_injection_fails_even_if_archive_has_both_modalities(self):
        cases = [*TRAINING_MENINGIOMA_CASES[:-1], QUARANTINED_EVALUATION_BRATS[0]]
        with self.assertRaisesRegex(ValueError, "Quarantined"):
            validate_training_cases(cases, self.archive_members(cases))

    def test_missing_gtv_fails_before_extraction(self):
        cases = TRAINING_MENINGIOMA_CASES
        members = self.archive_members(cases)
        case = cases[0]
        members.remove(f"BraTS-MEN-RT-Train-v2/{case}/{case}_gtv.nii.gz")
        with self.assertRaisesRegex(ValueError, "Missing paired"):
            validate_training_cases(cases, members)


if __name__ == "__main__":
    unittest.main()
