#!/usr/bin/env python3
"""Automated tests for P5 data engineering pipeline, ROI extraction, and safety gates."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from p5_data_pipeline import (
    QUARANTINED_VS_TEST_CASES,
    SCHEMA_VERSION,
    CaseAuditStatus,
    QuarantinedPatientViolation,
    SpatialContractViolation,
    SplittingQualificationRejected,
    assert_splitting_eligible,
    audit_and_index_all_local_cases,
    evaluate_splitting_qualification,
    extract_contralateral_local_control,
    extract_standardized_3d_roi,
    generate_3panel_visual_overlay,
    save_roi_artifact_and_metadata,
    screen_cross_dataset_duplicates,
    verify_safe_roi_reload,
    verify_volume_spatial_contract,
)


class TestP5DataPipeline(unittest.TestCase):
    """Test suite for P5 data engineering pipeline, safety gates, and artifact integrity."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.root = _ROOT

    def test_01_case_indexing_and_archive_audit(self) -> None:
        """Test case-by-case audit of local assets and uncertainty tracking."""
        inventory = audit_and_index_all_local_cases(self.root)
        self.assertEqual(inventory["schema"], SCHEMA_VERSION)

        # VS audit & quarantine
        vs = inventory["vestibular_schwannoma"]
        self.assertEqual(vs["quarantined_test_count"], 45)
        self.assertEqual(vs["local_usable_training_cases_count"], 0)
        for qcase in QUARANTINED_VS_TEST_CASES:
            self.assertIn(qcase, vs["cases"])
            self.assertEqual(
                vs["cases"][qcase]["status"],
                CaseAuditStatus.QUARANTINED_TEST_BENCHMARK.value,
            )
            self.assertFalse(vs["cases"][qcase]["usable_for_training"])
            self.assertFalse(vs["cases"][qcase]["contralateral_extraction_allowed"])

        # Meningioma audit
        men = inventory["meningioma"]
        self.assertEqual(men["archive_cases_total"], 500)
        self.assertEqual(men["qualified_count"], 491)
        self.assertEqual(men["pending_confirmation_count"], 0)
        self.assertEqual(men["quarantined_evaluation_count"], 9)
        self.assertEqual(men["excluded_count"], 0)

        # Check credibility and applicability
        sample_case = men["cases"]["BraTS-MEN-RT-0002-1"]
        self.assertEqual(sample_case["tumor_type_label_credibility"], "HIGH_CHALLENGE_COHORT_VERIFIED")
        self.assertEqual(sample_case["roi_applicability"], "APPLICABLE_FOR_3CLASS_INVESTIGATION")
        self.assertIn("who_grade_missing", sample_case)

        # Uncertainty counts
        unc = men["uncertainty_counts"]
        self.assertEqual(unc["gtv_semantic_ambiguity"], 500)
        self.assertEqual(unc["postoperative_status_missing"], 500)
        self.assertEqual(unc["who_grade_unspecified"], 256)

        # Glioma audit
        glioma = inventory["glioma"]
        self.assertEqual(glioma["total_local_cases"], 0)
        self.assertNotIn("ReMIND-017", glioma["cases"])
        self.assertIn("ReMIND-017", inventory["excluded_label_conflicts"])
        self.assertEqual(glioma["status"], "SAMPLE_INSUFFICIENT_FOR_STANDALONE_TRAINING")

    def test_02_spatial_contract_verification_and_negative_rejections(self) -> None:
        """Test spatial and physical contract checks with synthetic positive and negative cases."""
        shape = (60, 64, 64)
        affine = np.eye(4)
        img = np.random.normal(100.0, 15.0, shape).astype(np.float32)
        mask = np.zeros(shape, dtype=np.uint8)
        mask[25:35, 25:35, 25:35] = 1

        # Positive case
        verify_volume_spatial_contract(img, mask, affine, affine)

        # Negative 1: Shape mismatch
        mask_bad_shape = np.zeros((50, 64, 64), dtype=np.uint8)
        with self.assertRaises(SpatialContractViolation):
            verify_volume_spatial_contract(img, mask_bad_shape, affine, affine)

        # Negative 2: Affine mismatch
        affine_bad = np.eye(4)
        affine_bad[0, 3] = 100.0
        with self.assertRaises(SpatialContractViolation):
            verify_volume_spatial_contract(img, mask, affine, affine_bad)

        # Negative 3: Non-finite intensity (NaN/Inf)
        img_nan = img.copy()
        img_nan[10, 10, 10] = np.nan
        with self.assertRaises(SpatialContractViolation):
            verify_volume_spatial_contract(img_nan, mask, affine, affine)

        # Negative 4: Degenerate zero variance
        img_zero_var = np.full(shape, 42.0, dtype=np.float32)
        with self.assertRaises(SpatialContractViolation):
            verify_volume_spatial_contract(img_zero_var, mask, affine, affine)

        # Negative 5: Empty mask (0 voxels)
        mask_empty = np.zeros(shape, dtype=np.uint8)
        with self.assertRaises(SpatialContractViolation):
            verify_volume_spatial_contract(img, mask_empty, affine, affine)

    def test_03_standardized_3d_roi_extraction_and_mapping(self) -> None:
        """Test 3D ROI extraction, normalization, and origin-space mapping."""
        shape = (100, 120, 120)
        affine = np.diag([0.5, 0.5, 1.5, 1.0])
        affine[0, 3] = -30.0
        affine[1, 3] = -40.0
        affine[2, 3] = -50.0

        img = np.random.normal(200.0, 30.0, shape).astype(np.float32)
        mask = np.zeros(shape, dtype=np.uint8)
        mask[40:55, 50:70, 50:70] = 1  # lesion box

        roi_tensor, mapping = extract_standardized_3d_roi(img, mask, affine)

        # Tensor shape and dtype
        self.assertEqual(roi_tensor.shape, (2, 64, 64, 64))
        self.assertEqual(roi_tensor.dtype, np.float32)

        # Channel 0 range: clipped within [-5.0, 5.0]
        c0 = roi_tensor[0]
        self.assertGreaterEqual(float(np.min(c0)), -5.0)
        self.assertLessEqual(float(np.max(c0)), 5.0)

        # Channel 1: binary mask non-empty
        c1 = roi_tensor[1]
        self.assertTrue(np.all((c1 == 0.0) | (c1 == 1.0)))
        self.assertGreater(int(np.sum(c1 > 0.5)), 0)

        # Spatial mapping
        self.assertEqual(len(mapping.roi_zyx_slices), 3)
        self.assertEqual(len(mapping.roi_world_center_xyz), 3)
        self.assertEqual(len(mapping.roi_physical_extent_xyz), 3)
        self.assertEqual(mapping.original_shape, list(shape))

    def test_04_contralateral_local_control_safety_gates(self) -> None:
        """Test contralateral ROI extraction and strict isolation of quarantined test cases."""
        shape = (80, 100, 100)
        affine = np.diag([1.0, 1.0, 1.0, 1.0])
        affine[0, 3] = -50.0  # Center x=50 at RAS world x=0
        img = np.random.normal(150.0, 20.0, shape).astype(np.float32)
        mask = np.zeros(shape, dtype=np.uint8)
        mask[30:40, 40:50, 60:70] = 1  # unilateral lesion

        # Negative gate: Quarantined test case MUST be rejected!
        with self.assertRaises(QuarantinedPatientViolation):
            extract_contralateral_local_control(img, mask, affine, "case_203")

        with self.assertRaises(QuarantinedPatientViolation):
            extract_contralateral_local_control(img, mask, affine, "case_240")

        # Positive case on non-quarantined case (e.g. pilot fixture case_202)
        roi_contra, meta_contra = extract_contralateral_local_control(img, mask, affine, "case_202")
        self.assertEqual(roi_contra.shape, (2, 64, 64, 64))
        # Contralateral control mask MUST be 0 (no positive lesion labeled)
        self.assertEqual(int(np.sum(roi_contra[1] > 0.5)), 0)

        # Strict safety stamps
        self.assertFalse(meta_contra["ground_truth_negative"])
        self.assertFalse(meta_contra["radiological_confirmation"])
        self.assertEqual(meta_contra["status"], "CANDIDATE_PENDING_REVIEW")
        self.assertIn("同患者局部解剖对照", meta_contra["disclaimer"])
        self.assertIn("不能替代无瘤患者或证明患者级特异性", meta_contra["disclaimer"])
        self.assertIn("不赋予阴性真值", meta_contra["disclaimer"])

    def test_05_visual_overlay_and_safe_reload(self) -> None:
        """Test 3-panel PNG overlay generation and allow_pickle=False safe reload."""
        roi_tensor = np.zeros((2, 64, 64, 64), dtype=np.float32)
        roi_tensor[0] = np.random.uniform(-2.0, 2.0, (64, 64, 64))
        roi_tensor[1, 28:36, 28:36, 28:36] = 1.0

        meta = {
            "case_id": "test_case_001",
            "disease_class": "meningioma",
            "status": "QUALIFIED_FOR_TEST",
        }

        with tempfile.TemporaryDirectory() as td:
            tmp_p = Path(td)
            npz_path = tmp_p / "test_roi.npz"
            png_path = tmp_p / "test_overlay.png"

            # 1. Save artifact
            save_roi_artifact_and_metadata(roi_tensor, meta, npz_path)
            self.assertTrue(npz_path.is_file())

            # 2. Generate visual overlay
            generate_3panel_visual_overlay(roi_tensor, png_path)
            self.assertTrue(png_path.is_file())

            # Verify image dimensions: 3 panels of 128x128 = 384x128
            with Image.open(png_path) as im:
                self.assertEqual(im.size, (384, 128))
                self.assertEqual(im.mode, "RGB")

            # 3. Safe reload verification (allow_pickle=False)
            receipt = verify_safe_roi_reload(npz_path)
            self.assertEqual(receipt["status"], "PASS_SAFE_RELOAD_VERIFIED")
            self.assertEqual(receipt["shape"], [2, 64, 64, 64])
            self.assertEqual(receipt["metadata"]["case_id"], "test_case_001")

    def test_06_deduplication_tool_and_disclaimer(self) -> None:
        """Test cross-dataset deduplication screening tool and disclaimer."""
        h1 = np.ones(256, dtype=np.float32) / 256.0
        h2 = h1.copy()

        cases = [
            {"case_id": "TCIA-01", "dataset": "TCIA-VS", "hist_256": h1, "age": "50", "sex": "M", "field_strength": 1.5},
            {"case_id": "BraTS-01", "dataset": "BraTS-MEN", "hist_256": h2, "age": "50", "sex": "M", "field_strength": 1.5},
        ]

        report = screen_cross_dataset_duplicates(cases)
        self.assertEqual(report["total_cases_screened"], 2)
        self.assertEqual(report["suspected_matches_count"], 1)
        self.assertTrue(report["zero_collision_does_not_rule_out_duplicates"])
        self.assertIn("直方图相似度只能筛查疑似重复，不能证明患者去重完成", report["explicit_warning"])
        self.assertIn("哈希与元数据无碰撞不等于已经排除跨数据集重复患者", report["explicit_warning"])

    def test_07_splitting_qualification_real_rejection(self) -> None:
        """Test splitting qualification gate strictly rejects when prerequisites are not met."""
        inventory = audit_and_index_all_local_cases(self.root)
        dedup_report = screen_cross_dataset_duplicates([])

        report = evaluate_splitting_qualification(inventory, dedup_report)
        self.assertEqual(report["qualification_status"], "REJECTED_PREREQUISITES_NOT_MET")
        self.assertFalse(report["is_eligible"])
        self.assertFalse(report["prototype_classification_trainable"])
        self.assertFalse(report["full_system_and_negative_acceptance_ready"])
        self.assertIn("严格解耦", report["decoupling_statement"])
        self.assertGreater(report["blocking_gaps_count"], 0)

        # Rejection assertion MUST raise SplittingQualificationRejected
        with self.assertRaises(SplittingQualificationRejected) as ctx:
            assert_splitting_eligible(report)
        self.assertIn("数据划分资格检查被真实拒绝", str(ctx.exception))

    def test_08_cli_execution_with_temp_dir(self) -> None:
        """Test full pipeline CLI writes all expected directories and summary."""
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "pipeline_run"
            res = subprocess.run(
                [
                    sys.executable,
                    str(self.root / "p5_data_pipeline.py"),
                    "--output-dir",
                    str(out_dir),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"Pipeline CLI failed: {res.stderr}")
            self.assertTrue((out_dir / "pipeline_summary.json").is_file())
            self.assertTrue((out_dir / "index" / "case_inventory_and_index.json").is_file())
            self.assertTrue((out_dir / "deduplication" / "deduplication_audit_report.json").is_file())
            self.assertTrue((out_dir / "splitting" / "splitting_qualification_report.json").is_file())

            # Check that ROIs and overlays were written
            roi_files = list((out_dir / "rois").glob("*_roi.npz"))
            overlay_files = list((out_dir / "overlays").glob("*_overlay.png"))
            self.assertGreater(len(roi_files), 5)
            self.assertEqual(len(roi_files), len(overlay_files))


if __name__ == "__main__":
    unittest.main()
