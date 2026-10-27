"""Unit tests for TCIA VS 15-case data preparation, isolation, and PKG-P4-04A OOD execution."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from p5_data_pipeline import verify_safe_roi_reload

ROOT = Path(__file__).resolve().parent.parent
BATCH15_DIR = ROOT / "Annotation_Projects" / "tcia-vs-seg-batch15"
OOD_DIR = ROOT / "Annotation_Projects" / "goal-20261024" / "P4-vs-seg-pkg04a-ood"
GLIOMA_BLOCKER_FILE = ROOT / "Annotation_Projects" / "synapse-brats-glioma-blocker.json"


class TestGoalP5VS15AndOOD(unittest.TestCase):
    def test_01_glioma_blocker_record_and_constraints(self):
        """Verify BraTS Glioma download blocker is properly documented with constraints."""
        self.assertTrue(GLIOMA_BLOCKER_FILE.is_file(), "Glioma blocker record must exist")
        doc = json.loads(GLIOMA_BLOCKER_FILE.read_text(encoding="utf-8"))
        self.assertEqual(doc["status"], "BLOCKED_AWAITING_USER_ACCESS_REQUIREMENT_ACCEPTANCE")
        self.assertIn("9606684", str(doc["blocker_reasons"]))
        self.assertIn("2 GiB", str(doc["blocker_reasons"]))
        self.assertIn("ReMIND-017", doc["local_glioma_status"])

    def test_02_vs15_manifest_and_download_integrity(self):
        """Verify 15 VS cases manifest and download receipts."""
        manifest_file = BATCH15_DIR / "manifest.json"
        self.assertTrue(manifest_file.is_file(), "Manifest file must exist")
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["patients"]), 15)
        self.assertEqual(manifest["total_series_count"], 45)  # 15 T1 + 30 RTSTRUCT
        self.assertLess(manifest["total_official_uncompressed_bytes"], 2 * 1024**3)

        receipt_file = BATCH15_DIR / "download_receipt.json"
        self.assertTrue(receipt_file.is_file(), "Download receipt file must exist")
        receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
        self.assertEqual(receipt["download_status"], "COMPLETED")
        self.assertEqual(receipt["total_series"], 45)
        self.assertLess(receipt["total_zip_bytes"], 2 * 1024**3)

    def test_03_vs15_pairing_and_roi_artifacts(self):
        """Verify T1/RTSTRUCT pairing and standardized 3D ROI artifacts."""
        pairing_file = BATCH15_DIR / "pairing.json"
        self.assertTrue(pairing_file.is_file(), "Pairing file must exist")
        pairing = json.loads(pairing_file.read_text(encoding="utf-8"))
        self.assertEqual(pairing["total_cases"], 15)

        roi_dir = BATCH15_DIR / "rois"
        self.assertTrue(roi_dir.is_dir(), "ROI directory must exist")
        png_dir = roi_dir / "png"
        self.assertTrue(png_dir.is_dir(), "PNG overlays directory must exist")

        for case_info in pairing["cases"]:
            p_id = case_info["patient_id"]
            npz_path = roi_dir / f"{p_id}_roi.npz"
            self.assertTrue(npz_path.is_file(), f"ROI npz missing for {p_id}")

            reload_check = verify_safe_roi_reload(npz_path)
            self.assertEqual(reload_check["status"], "PASS_SAFE_RELOAD_VERIFIED")
            self.assertEqual(reload_check["shape"], [2, 64, 64, 64])
            meta = reload_check["metadata"]
            self.assertEqual(meta["tumor_type"], "schwannoma")
            self.assertGreater(meta["foreground_voxels"], 0)

            png_path = png_dir / f"{p_id}_overlay.png"
            self.assertTrue(png_path.is_file(), f"Overlay PNG missing for {p_id}")
            self.assertGreater(png_path.stat().st_size, 5000)

    def test_04_vs15_test_set_isolation_and_disclaimer(self):
        """Verify strict test-set isolation from 45 sealed test cases and disclaimer."""
        isolation_file = BATCH15_DIR / "isolation_and_deduplication_report.json"
        self.assertTrue(isolation_file.is_file(), "Isolation report must exist")
        report = json.loads(isolation_file.read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "ISOLATION_VERIFIED")
        self.assertEqual(report["patient_isolation_status"], "PASS_ZERO_OVERLAP")
        self.assertEqual(report["direct_patient_id_overlap_count"], 0)
        self.assertEqual(report["direct_patient_id_overlap"], [])
        self.assertEqual(report["batch15_cohort_size"], 15)
        self.assertEqual(report["sealed_test_cohort_size"], 45)
        self.assertIn("直方图相似度只能筛查疑似重复", report["deduplication_disclaimer"])
        self.assertIn("不能证明患者去重完成", report["deduplication_disclaimer"])

    def test_05_ood_execution_and_metrics_contract(self):
        """Verify PKG-P4-04A 7-case OOD execution, failure/metric receipts and strict gate closure."""
        report_file = OOD_DIR / "pkg_p4_04a_execution_report.json"
        if not report_file.is_file():
            self.skipTest("PKG-P4-04A execution report not yet finalized (still running)")

        report = json.loads(report_file.read_text(encoding="utf-8"))
        self.assertEqual(report["package_id"], "PKG-P4-04A")
        self.assertTrue(report["real_forward_executed"])
        self.assertEqual(report["cases_executed_count"], 7)
        self.assertEqual(report["type_status_unknown_preservation_rate"], 1.0)
        self.assertFalse(report["product_execution_admission"])
        self.assertFalse(report["lesion_type_admission"])

        case_dirs = [
            "ReMIND-017",
            "BraTS-MEN-RT-0498-1",
            "BraTS-MEN-RT-0299-1",
            "BraTS-MEN-RT-0478-1",
            "BraTS-MEN-RT-0422-1",
            "BraTS-MEN-RT-0528-1",
            "BraTS-MEN-RT-0200-1",
        ]
        for c_id in case_dirs:
            c_dir = OOD_DIR / c_id
            self.assertTrue(c_dir.is_dir(), f"Case directory missing: {c_id}")
            run_file = c_dir / "run.json"
            self.assertTrue(run_file.is_file(), f"run.json missing for {c_id}")
            run_doc = json.loads(run_file.read_text(encoding="utf-8"))
            self.assertEqual(run_doc["threads"], 1)
            self.assertEqual(run_doc["max_attempts"], 1)
            self.assertFalse(run_doc["product_execution_admission"])
            self.assertFalse(run_doc["lesion_type_admission"])
            self.assertEqual(run_doc["type_status"], "unknown")
            self.assertLess(run_doc["sampled_peak_rss_bytes"], 16 * 1024**3)

            metrics_file = c_dir / "metrics.json"
            if run_doc["status"] == "succeeded":
                self.assertTrue(metrics_file.is_file(), f"metrics.json missing for succeeded case {c_id}")
                m_doc = json.loads(metrics_file.read_text(encoding="utf-8"))
                self.assertEqual(m_doc["type_status"], "unknown")
                self.assertFalse(m_doc["product_execution_admission"])
                self.assertFalse(m_doc["lesion_type_admission"])
                mask_file = c_dir / "restored-candidate-mask-zyx.npy"
                self.assertTrue(mask_file.is_file(), f"Restored mask missing for {c_id}")


if __name__ == "__main__":
    unittest.main()
