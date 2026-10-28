#!/usr/bin/env python3
"""Unit tests for P5 classification data preparation, healthy negative audit, and resource budget."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from p5_data_preparation_and_negative_audit import (
    SCHEMA_VERSION,
    audit_available_local_assets,
    audit_classification_data_split_and_deduplication,
    audit_healthy_negative_cet1_sources,
    audit_three_way_evaluation_methodology,
    calculate_developer_training_resource_budget,
    generate_full_p5_preparation_report,
)


class TestGoalP5ClassificationDataPreparation(unittest.TestCase):
    """Test suite verifying P5 data preparation, negative control audit, and resource budgeting."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.root = _ROOT

    def test_01_local_assets_inventory(self) -> None:
        """Test local inventory correctly accounts for VS, Meningioma, and Glioma."""
        assets = audit_available_local_assets(self.root)
        self.assertIn("vestibular_schwannoma", assets)
        self.assertIn("meningioma", assets)
        self.assertIn("glioma", assets)

        vs = assets["vestibular_schwannoma"]
        self.assertEqual(vs["held_out_test_cases_quarantined"]["count"], 45)
        self.assertEqual(
            vs["held_out_test_cases_quarantined"]["status"],
            "PROTECTED_FINAL_TEST_BENCHMARK_STRICTLY_FORBIDDEN_FOR_TRAINING",
        )
        self.assertEqual(vs["pilot_case_quarantined"]["case_id"], "case_202")
        self.assertEqual(vs["local_usable_training_cases_count"], 0)
        self.assertEqual(vs["external_asset_gap"]["un_downloaded_training_cases"], 194)
        self.assertIn("recommended_small_batch", vs["external_asset_gap"])
        self.assertEqual(vs["external_asset_gap"]["recommended_small_batch"]["case_count"], 15)

        men = assets["meningioma"]
        self.assertEqual(men["archive_cases_count"], 500)
        self.assertEqual(men["qualified_training_cases_count"], 491)
        self.assertEqual(men["tumor_type_label_credibility"], "HIGH_CHALLENGE_COHORT_VERIFIED")
        self.assertEqual(men["roi_applicability"], "APPLICABLE_FOR_3CLASS_INVESTIGATION")
        self.assertEqual(
            men["local_storage_status"],
            "ALREADY_ARCHIVED_ON_LOCAL_DISK_ZERO_DOWNLOAD_NEEDED",
        )
        self.assertEqual(men["download_required_bytes"], 0)
        self.assertGreater(men["archive_bytes"], 10 * 1024 * 1024 * 1024)
        self.assertEqual(men["clinical_metadata"]["rows"], 570)
        self.assertEqual(men["clinical_metadata"]["who_grade_distribution"]["WHO_Grade_1"], 169)

        glioma = assets["glioma"]
        self.assertEqual(glioma["total_local_cases"], 0)
        self.assertEqual(glioma["local_cases"], [])
        self.assertEqual(glioma["excluded_label_conflicts"][0]["case_id"], "ReMIND-017")
        self.assertIn("recommended_small_batch", glioma["external_asset_gap"]["candidate_dataset_1"])
        self.assertEqual(glioma["external_asset_gap"]["candidate_dataset_1"]["recommended_small_batch"]["case_count"], 15)
        self.assertIn("BraTS 2023 / 2024 Adult Glioma Challenge", glioma["external_asset_gap"]["candidate_dataset_1"]["name"])

    def test_02_healthy_negative_cet1_audit(self) -> None:
        """Test healthy negative ceT1 sources investigation and ethical/scientific constraints."""
        neg = audit_healthy_negative_cet1_sources()
        self.assertIn("fundamental_medical_and_ethical_constraint", neg)
        constraint = neg["fundamental_medical_and_ethical_constraint"]
        self.assertIn("健康无瘤志愿者不能为了科研目的无指征接受含钆对比剂", constraint)
        self.assertIn("IXI、OASIS-1/2/3、Cam-CAN、HCP", constraint)

        # Fatal shortcut learning flaw
        flaw = neg["fatal_flaw_in_naive_public_datasets"]
        self.assertIn("PMC8994792", flaw["identified_shortcut_vulnerability"])
        self.assertIn("Shortcut Learning", flaw["identified_shortcut_vulnerability"])
        self.assertIn("绝对禁止将平扫 T1 冒充 ceT1 阴性对照使用", flaw["strict_inclusion_rule"])

        # Evaluated sources
        sources = neg["four_viable_negative_sources_evaluated"]
        self.assertIn("source_1_contralateral_normal_anatomy_internal_control", sources)
        src1 = sources["source_1_contralateral_normal_anatomy_internal_control"]
        self.assertEqual(src1["feasibility"], "FEASIBLE_IMMEDIATELY_NO_EXTERNAL_DOWNLOAD")
        self.assertIn("健侧内听道", src1["details"])

        src4 = sources["source_4_rejected_non_contrast_datasets"]
        self.assertEqual(src4["feasibility"], "STRICTLY_REJECTED")

        # Non-target tumor vs healthy negative distinction
        boundary = neg["non_target_tumor_vs_healthy_negative_boundary"]["strict_distinction"]
        self.assertIn("严禁混淆", boundary)
        self.assertIn("绝不能计为'健康无瘤阴性对照'", boundary)

    def test_03_three_way_evaluation_methodology(self) -> None:
        """Test distinction between target efficacy, OOD response, and healthy negative false positives."""
        eval_method = audit_three_way_evaluation_methodology()
        cats = eval_method["three_distinct_evaluation_categories"]

        self.assertIn("category_1_target_pathology_segmentation", cats)
        self.assertIn("category_2_non_target_pathology_response", cats)
        self.assertIn("category_3_healthy_negative_false_positives", cats)

        cat2 = cats["category_2_non_target_pathology_response"]
        self.assertIn("若输出全零体素：仅为默认阈值下的未激活现象", cat2["result_interpretation_rules"][0])
        self.assertIn("严禁将非目标肿瘤的测试结果计入健康阴性特异性统计", cat2["result_interpretation_rules"][2])

        cat3 = cats["category_3_healthy_negative_false_positives"]
        self.assertIn("False Positive Rate (FPR)", cat3["metrics"][0])

        # Energy abstention status
        energy = eval_method["open_set_energy_abstention_methodological_status"]
        self.assertEqual(energy["current_status"], "待验证方法学设计假设（UNIMPLEMENTED_EMPIRICAL_HYPOTHESIS）")
        self.assertIn("严正界定", energy["explicit_boundary_statement"])
        self.assertIn("绝不能伪称为'已实现开集能量拒识智能'", energy["explicit_boundary_statement"])

    def test_04_split_and_deduplication_gate(self) -> None:
        """Test cross-dataset deduplication gate and patient-level splitting."""
        split_audit = audit_classification_data_split_and_deduplication(self.root)
        gate = split_audit["cross_dataset_deduplication_gate"]

        self.assertEqual(gate["gate_id"], "MANDATORY_PRE_SPLIT_DEDUPLICATION_GATE")
        self.assertEqual(gate["status"], "MANDATORY_GATE_PENDING_BEFORE_SPLIT")
        self.assertIn("3D 归一化体素感知哈希", gate["three_tier_deduplication_algorithm"]["tier_1_image_feature_hash"]["method"])
        self.assertIn("直方图相似度只能筛查疑似重复", gate["three_tier_deduplication_algorithm"]["tier_1_image_feature_hash"]["disclaimer"])
        self.assertIn("元数据交叉碰撞排查", gate["three_tier_deduplication_algorithm"]["tier_2_dicom_and_clinical_metadata_collision"]["method"])
        self.assertIn("测试账本单向零泄漏审计", gate["three_tier_deduplication_algorithm"]["tier_3_test_set_isolation_audit"]["method"])

        rules = split_audit["patient_level_split_specification"]["core_rules"]
        self.assertTrue(any("严格患者级" in r for r in rules))
        self.assertTrue(any("严禁切片级" in r for r in rules))

    def test_05_developer_training_resource_budget(self) -> None:
        """Test mathematical accuracy of 3D ResNet-18 resource budgeting."""
        budget = calculate_developer_training_resource_budget()

        # Architecture & parameters
        arch = budget["model_architecture"]
        self.assertEqual(arch["name"], "3D ResNet-18 (MedicalNet Backbone / MONAI)")
        self.assertEqual(arch["input_shape"], [2, 64, 64, 64])
        self.assertEqual(arch["parameter_count"], 11_173_955)
        self.assertEqual(arch["output_classes"], ["vestibular_schwannoma", "meningioma", "glioma"])
        self.assertEqual(arch["gflops_per_roi_forward"], 33.2)

        # Compute estimates & measurements
        theo = budget["theoretical_compute_estimates"]
        self.assertEqual(theo["samples_per_epoch"], 796)
        self.assertEqual(theo["target_epochs"], 60)
        self.assertEqual(theo["total_estimated_petaflops"], 4.76)

        hw = budget["hardware_benchmark_measurements"]
        self.assertEqual(hw["local_cpu_measured"]["benchmark_status"], "BENCHMARKED_ON_LOCAL_HARDWARE")
        self.assertEqual(hw["gpu_theoretical_extrapolations"]["high_end_profile"]["estimated_vram_gib"], 3.5)
        self.assertEqual(hw["gpu_theoretical_extrapolations"]["cpu_training_profile"]["estimated_rss_gib"], 4.0)

        # End user profile
        user = budget["end_user_inference_profile"]
        self.assertFalse(user["user_training_required"])
        self.assertEqual(user["device"], "CPU (Single thread default, no GPU required for end user)")
        self.assertEqual(user["peak_inference_memory_mb"], 250)

    def test_06_report_generation_and_json_disk_artifact(self) -> None:
        """Test full report generation and disk artifact validation."""
        report = generate_full_p5_preparation_report(self.root)
        self.assertEqual(report["schema"], SCHEMA_VERSION)
        self.assertEqual(report["status"], "PASS_DATA_PREPARATION_AND_NEGATIVE_AUDIT_ESTABLISHED")

        # Boundary flags
        bounds = report["scope_boundaries"]
        self.assertFalse(bounds["real_forward_inference_executed"])
        self.assertFalse(bounds["external_downloads_executed"])
        self.assertFalse(bounds["model_training_executed"])
        self.assertFalse(bounds["product_execution_admission"])
        self.assertEqual(bounds["commercial_and_data_licensing"], "ACADEMIC_RESEARCH_ONLY_NO_COMMERCIAL_ADMISSION")
        self.assertFalse(bounds["lesion_type_admission_opened"])

        # Check existing disk artifact
        artifact_path = self.root / "Annotation_Projects" / "goal-20261024" / "P5-classification-data-prep" / "data_preparation_and_negative_audit.json"
        self.assertTrue(artifact_path.is_file(), "Generated JSON artifact must exist on disk")
        disk_data = json.loads(artifact_path.read_text(encoding="utf-8"))
        self.assertEqual(disk_data["schema"], SCHEMA_VERSION)
        self.assertEqual(disk_data["part_1_local_available_assets_inventory"]["vestibular_schwannoma"]["held_out_test_cases_quarantined"]["count"], 45)

    def test_07_cli_execution_with_temp_output(self) -> None:
        """Test CLI execution writes valid JSON to custom output path."""
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "custom_report.json"
            res = subprocess.run(
                [
                    sys.executable,
                    str(self.root / "p5_data_preparation_and_negative_audit.py"),
                    "--output",
                    str(out_file),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"CLI failed: {res.stderr}")
            self.assertTrue(out_file.is_file())
            loaded = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(loaded["schema"], SCHEMA_VERSION)


if __name__ == "__main__":
    unittest.main()
