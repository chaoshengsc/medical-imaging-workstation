"""Automated tests for P5 Meningioma 15-case batch, dataset loader, and audit contracts."""

import json
import unittest
from pathlib import Path

import numpy as np

from p5_classification_dataset import (
    DatasetContractViolation,
    LesionROIDataset,
    inspect_dataset_distributions,
    verify_patient_level_split,
)


class TestGoalP5Men15AndDataset(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(__file__).resolve().parent.parent
        cls.men_dir = cls.root / "Annotation_Projects" / "meningioma-batch15"
        cls.vs_dir = cls.root / "Annotation_Projects" / "tcia-vs-seg-batch15"
        cls.summary_file = cls.root / "Annotation_Projects" / "p5_evidence_and_audit_summary.json"

    def test_meningioma_batch15_artifacts_and_safe_reload(self):
        """Verify 15 Meningioma ROIs, safe allow_pickle=False reload, and visual overlays."""
        self.assertTrue(self.men_dir.is_dir(), "meningioma-batch15 directory missing")
        rois_dir = self.men_dir / "rois"
        png_dir = rois_dir / "png"

        summary_path = self.men_dir / "roi_extraction_summary.json"
        manifest_path = self.men_dir / "manifest.json"
        self.assertTrue(summary_path.is_file(), "roi_extraction_summary.json missing")
        self.assertTrue(manifest_path.is_file(), "manifest.json missing")

        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        self.assertEqual(summary["total_extracted_rois"], 15)
        self.assertEqual(len(summary["cases"]), 15)

        for c in summary["cases"]:
            self.assertTrue(c["reload_verified"], f"Reload verification failed for {c['patient_id']}")
            npz_p = rois_dir / c["roi_npz_path"]
            png_p = png_dir / c["roi_png_path"]
            json_p = npz_p.with_suffix(".json")

            self.assertTrue(npz_p.is_file(), f"NPZ file missing: {npz_p}")
            self.assertTrue(png_p.is_file(), f"PNG overlay missing: {png_p}")
            self.assertTrue(json_p.is_file(), f"Companion JSON missing: {json_p}")
            self.assertGreater(png_p.stat().st_size, 0)

            # Strict allow_pickle=False load
            with np.load(npz_p, allow_pickle=False) as data:
                self.assertIn("roi_array", data)
                self.assertIn("metadata_bytes", data)
                arr = data["roi_array"]
                self.assertEqual(arr.shape, (2, 64, 64, 64))
                self.assertEqual(arr.dtype, np.float32)
                self.assertTrue(np.all(np.isfinite(arr)))

                meta = json.loads(bytes(data["metadata_bytes"]).decode("utf-8"))
                self.assertEqual(meta["disease_class"], "meningioma")
                self.assertTrue(meta["grid_is_index_cubic_not_physically_isotropic"])
                self.assertIn("grid_spacing_note", meta)
                self.assertIn("cross_dataset_source_bias_note", meta)

    def test_reusable_lesion_roi_dataset_loader(self):
        """Verify LesionROIDataset loads both VS and Meningioma samples cleanly."""
        vs_rois = sorted((self.vs_dir / "rois").glob("*.npz"))[:3]
        men_rois = sorted((self.men_dir / "rois").glob("*.npz"))[:3]
        self.assertEqual(len(vs_rois), 3)
        self.assertEqual(len(men_rois), 3)

        ds = LesionROIDataset(vs_rois + men_rois, split_name="test_mix")
        self.assertEqual(len(ds), 6)
        self.assertEqual(len(ds.patient_ids), 6)

        # Check item contract
        arr, label, meta = ds[0]
        self.assertEqual(arr.shape, (2, 64, 64, 64))
        self.assertEqual(arr.dtype, np.float32)
        self.assertEqual(label, 0)  # VS = 0
        self.assertEqual(meta["tumor_type"], "schwannoma")

        arr_men, label_men, meta_men = ds[3]
        self.assertEqual(arr_men.shape, (2, 64, 64, 64))
        self.assertEqual(label_men, 1)  # Meningioma = 1
        self.assertEqual(meta_men["tumor_type"], "meningioma")

    def test_patient_level_split_isolation_and_rejections(self):
        """Verify strict patient separation and rejection of patient leakage and sealed benchmarks."""
        vs_train = [self.vs_dir / "rois" / f"VS-SEG-{i:03d}_roi.npz" for i in range(4, 14)]
        vs_val = [self.vs_dir / "rois" / f"VS-SEG-{i:03d}_roi.npz" for i in range(14, 19)]
        men_cases_train = [
            "BraTS-MEN-RT-0498-1", "BraTS-MEN-RT-0299-1", "BraTS-MEN-RT-0478-1", "BraTS-MEN-RT-0422-1", "BraTS-MEN-RT-0528-1",
            "BraTS-MEN-RT-0200-1", "BraTS-MEN-RT-0298-1", "BraTS-MEN-RT-0260-1", "BraTS-MEN-RT-0406-1", "BraTS-MEN-RT-0002-1"
        ]
        men_cases_val = [
            "BraTS-MEN-RT-0003-1", "BraTS-MEN-RT-0004-1", "BraTS-MEN-RT-0005-1", "BraTS-MEN-RT-0006-1", "BraTS-MEN-RT-0007-1"
        ]
        men_train = [self.men_dir / "rois" / f"{c}_roi.npz" for c in men_cases_train]
        men_val = [self.men_dir / "rois" / f"{c}_roi.npz" for c in men_cases_val]

        # Valid disjoint split must pass
        audit = verify_patient_level_split(vs_train + men_train, vs_val + men_val)
        self.assertEqual(audit["status"], "PASS")
        self.assertEqual(audit["verdict"], "PATIENT_SPLIT_ISOLATION_VERIFIED")
        self.assertEqual(audit["overlap_count"], 0)

        # Injected patient leakage must fail
        leaky_val = vs_val + [vs_train[0]]  # Add VS-SEG-004 to val
        with self.assertRaises(DatasetContractViolation):
            verify_patient_level_split(vs_train, leaky_val)

    def test_dataset_distributions_and_scientific_disclaimers(self):
        """Verify distribution audit outputs correct counts and explicit scientific disclaimers."""
        vs_train = [self.vs_dir / "rois" / f"VS-SEG-{i:03d}_roi.npz" for i in range(4, 14)]
        vs_val = [self.vs_dir / "rois" / f"VS-SEG-{i:03d}_roi.npz" for i in range(14, 19)]
        men_cases_train = [
            "BraTS-MEN-RT-0498-1", "BraTS-MEN-RT-0299-1", "BraTS-MEN-RT-0478-1", "BraTS-MEN-RT-0422-1", "BraTS-MEN-RT-0528-1",
            "BraTS-MEN-RT-0200-1", "BraTS-MEN-RT-0298-1", "BraTS-MEN-RT-0260-1", "BraTS-MEN-RT-0406-1", "BraTS-MEN-RT-0002-1"
        ]
        men_cases_val = [
            "BraTS-MEN-RT-0003-1", "BraTS-MEN-RT-0004-1", "BraTS-MEN-RT-0005-1", "BraTS-MEN-RT-0006-1", "BraTS-MEN-RT-0007-1"
        ]
        men_train = [self.men_dir / "rois" / f"{c}_roi.npz" for c in men_cases_train]
        men_val = [self.men_dir / "rois" / f"{c}_roi.npz" for c in men_cases_val]

        train_ds = LesionROIDataset(vs_train + men_train, split_name="train")
        val_ds = LesionROIDataset(vs_val + men_val, split_name="val")

        dist = inspect_dataset_distributions(train_ds, val_ds)
        self.assertEqual(dist["train_split"]["class_counts"]["schwannoma"], 10)
        self.assertEqual(dist["train_split"]["class_counts"]["meningioma"], 10)
        self.assertEqual(dist["val_split"]["class_counts"]["schwannoma"], 5)
        self.assertEqual(dist["val_split"]["class_counts"]["meningioma"], 5)

        disclaimers = dist["scientific_disclaimers"]
        self.assertIn("grid_is_index_cubic_not_physically_isotropic", disclaimers)
        self.assertIn("cross_dataset_source_bias_unresolved", disclaimers)
        self.assertIn("reference_mask_guided_patch_not_full_volume_detector", disclaimers)

    def test_p5_evidence_summary_and_tcia_proposal_contracts(self):
        """Verify summary report: VS historical positive runs, comparison analysis, and TCIA proposal."""
        self.assertTrue(self.summary_file.is_file(), "p5_evidence_and_audit_summary.json missing")
        summary = json.loads(self.summary_file.read_text(encoding="utf-8"))

        # 1. Historical VS Positive Success Evidence
        vs_pos = summary["vs_positive_evidence"]
        self.assertEqual(len(vs_pos["positive_vs_runs"]), 2)
        run203 = next(r for r in vs_pos["positive_vs_runs"] if r["case_id"] == "VS-SEG-203")
        self.assertGreater(run203["predicted_voxels"], 8000)
        self.assertGreater(run203["dice"], 0.95)

        # 2. Comparison between reference mask cropped prototype vs automated segmentation input
        comp = summary["comparison_analysis"]
        self.assertIn("reference_mask_cropped_prototype", comp)
        self.assertIn("automated_segmentation_input", comp)

        # 3. TCIA Glioma 15-case Proposal
        tcia_prop = summary["tcia_glioma_audit"]["proposed_15_cases_application"]
        self.assertEqual(tcia_prop["cases_count"], 15)
        self.assertLess(tcia_prop["total_official_uncompressed_bytes"], 1.5 * 1024 * 1024 * 1024)
        self.assertLess(tcia_prop["total_official_uncompressed_mb"], 600.0)


if __name__ == "__main__":
    unittest.main()
