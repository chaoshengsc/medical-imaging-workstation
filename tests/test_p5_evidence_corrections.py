"""Small synthetic metadata fixtures for P5 evidence corrections; no model or image reads."""

import io
import json
import os
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import p5_lesion_type_audit as audit
import p5_ood_and_feasibility as ood
import p5_remind_batch as batch
from p5_lesion_type_audit import (
    P5AuditError,
    build_p5_correction_report,
    write_new_audit_report,
)


class P5EvidenceCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.base = self.root / "Annotation_Projects"
        self.relative = {
            "clinical": "remind-glioma-batch15/metadata/clinical.xlsx",
            "glioma_manifest": "remind-glioma-batch15/manifest.json",
            "cohort": "classification-prototype-45/cohort.json",
            "p4_execution": "goal-20261024/P4-vs-seg-pkg04a-ood/pkg_p4_04a_execution_report.json",
            "legacy_p5": "goal-20261024/P4-vs-seg-audit-01/p5_readonly_audit.json",
            "legacy_ood": "goal-20261024/P4-vs-seg-audit-01/ood_precheck_and_p5_feasibility.json",
            "seg_reference_receipt": "research_model_artifacts/raidionics-meningioma-v12-95775129/remind017-real-cpu-20260927-01/seg-reference-audit.json",
        }
        self.case_ids = [
            "ReMIND-017", "BraTS-MEN-RT-0498-1", "BraTS-MEN-RT-0299-1",
            "BraTS-MEN-RT-0478-1", "BraTS-MEN-RT-0422-1",
            "BraTS-MEN-RT-0528-1", "BraTS-MEN-RT-0200-1",
        ]
        self.docs = {
            "clinical": b"SYNTHETIC CLINICAL FIXTURE",
            "glioma_manifest": {"clinical_sha256": batch.sha256(b"SYNTHETIC CLINICAL FIXTURE"), "cases": [
                {"patient_id": f"ReMIND-{i:03d}", "histopathology": "Glioblastoma"} for i in range(1, 16)
            ], "patients": [f"ReMIND-{i:03d}" for i in range(1, 16)]},
            "cohort": {"records": [{} for _ in range(45)], "stage": "data_prepared_not_trained",
                       "reference_mask_assisted": True, "source_label_confounding": True,
                       "source_only_baseline": {"correct": 15, "total": 15}},
            "p4_execution": {"package_id": "PKG-P4-04A", "cases_executed_count": 7,
                             "real_forward_executed": True, "all_cases_succeeded": True,
                             "cases": [{"case_id": case, "status": "succeeded", "type_status": "unknown",
                                        "pathology": "glioma" if case == "ReMIND-017" else "meningioma"}
                                       for case in self.case_ids],
                             "product_execution_admission": False, "lesion_type_admission": False,
                             "summary_metrics": {"cases_with_false_positive_activation": 0}},
            "legacy_p5": {"schema": "mui-p5-lesion-type-readonly-audit-v1",
                          "local_candidate_components": [{"component_id": "raidionics-mri-meningioma-onnx-v12",
                                                           "exploratory_local_evidence": {"remind_017_glioma_ood_case":
                                                                                          {"reference_label": "Glioma",
                                                                                           "predicted_foreground_voxels_on_glioma": 168,
                                                                                           "overlap_dice_with_glioma_seg": 0.5808695652173913}}}]},
            "legacy_ood": {"schema": "mui-p5-ood-precheck-and-feasibility-v2"},
            "seg_reference_receipt": {"reference_mask": {"label": "Glioma"},
                                      "model_candidate": {"foreground_voxels": 168},
                                      "overlap": {"dice": 0.5808695652173913}},
        }
        self.patches = []
        for name, rel in self.relative.items():
            path = self.base / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            value = self.docs[name]
            raw = value if isinstance(value, bytes) else json.dumps(value).encode()
            path.write_bytes(raw)
            field = {"clinical": "CLINICAL_SHA256", "glioma_manifest": "P5_MANIFEST_SHA256",
                     "cohort": "P5_COHORT_SHA256", "p4_execution": "P4_EXECUTION_SHA256",
                     "legacy_p5": "LEGACY_P5_SHA256", "legacy_ood": "LEGACY_OOD_SHA256",
                     "seg_reference_receipt": "SEG_REFERENCE_RECEIPT_SHA256"}[name]
            p = patch.object(batch, field, batch.sha256(raw))
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(batch, "clinical_rows", return_value={"ReMIND-017":
                         {"who_grade": "2", "histopathology": "Atypical meningioma"}})
        p.start()
        self.addCleanup(p.stop)

    def test_clinical_pathology_overrides_seg_template_and_old_report(self):
        report = build_p5_correction_report(self.root)
        evidence = report["evidence"]
        self.assertEqual(evidence["remind_017"]["clinical_histopathology"], "Atypical meningioma")
        self.assertEqual(evidence["remind_017"]["seg_display_label"], "Glioma")
        self.assertEqual(evidence["p4_execution"]["glioma_cases_count"], 0)
        self.assertEqual(evidence["glioma_manifest_cases"], 15)
        self.assertTrue(evidence["source_label_confounding"])
        self.assertNotIn("executable_command", report)
        self.assertFalse(report["lesion_type_admission_opened_by_this_correction"])

    def test_tampered_pinned_sources_rejected(self):
        for name in ("clinical", "glioma_manifest", "cohort", "p4_execution", "legacy_p5", "seg_reference_receipt"):
            with self.subTest(name=name):
                path = self.base / self.relative[name]
                old = path.read_bytes()
                path.write_bytes(old + b" ")
                try:
                    with self.assertRaisesRegex(ValueError, name):
                        batch.p5_evidence_snapshot(self.root)
                finally:
                    path.write_bytes(old)

    def test_consumed_package_and_schema_cannot_be_pending_or_new(self):
        path = self.base / self.relative["p4_execution"]
        old = path.read_bytes()
        changed = dict(self.docs["p4_execution"], real_forward_executed=False)
        raw = json.dumps(changed).encode()
        path.write_bytes(raw)
        try:
            with patch.object(batch, "P4_EXECUTION_SHA256", batch.sha256(raw)):
                with self.assertRaisesRegex(ValueError, "execution receipt"):
                    batch.p5_evidence_snapshot(self.root)
        finally:
            path.write_bytes(old)
        path = self.base / self.relative["legacy_p5"]
        old = path.read_bytes()
        changed = dict(self.docs["legacy_p5"], schema="mui-p5-lesion-type-readonly-audit-v2")
        raw = json.dumps(changed).encode()
        path.write_bytes(raw)
        try:
            with patch.object(batch, "LEGACY_P5_SHA256", batch.sha256(raw)):
                with self.assertRaisesRegex(ValueError, "legacy report schema"):
                    batch.p5_evidence_snapshot(self.root)
        finally:
            path.write_bytes(old)

    def test_report_create_exclusive(self):
        path = self.root / "new-report.json"
        write_new_audit_report({"schema": "synthetic"}, path)
        old = path.read_bytes()
        with self.assertRaises(P5AuditError):
            write_new_audit_report({"schema": "replacement"}, path)
        self.assertEqual(path.read_bytes(), old)
        linked = self.root / "linked"
        linked.symlink_to(self.base, target_is_directory=True)
        with self.assertRaises(P5AuditError):
            write_new_audit_report({"schema": "synthetic"}, linked / "report.json")
        failed = self.root / "failed.json"
        with patch.object(os, "link", side_effect=OSError("synthetic publish failure")):
            with self.assertRaisesRegex(OSError, "publish failure"):
                write_new_audit_report({"schema": "synthetic"}, failed)
        self.assertFalse(failed.exists())
        self.assertFalse(list(self.root.glob(".p5-audit-*")))

    def test_input_parent_symlink_rejected(self):
        source = self.base / "remind-glioma-batch15" / "metadata"
        physical = self.base / "remind-glioma-batch15" / "metadata-original"
        source.rename(physical)
        source.symlink_to(physical, target_is_directory=True)
        try:
            with self.assertRaisesRegex(ValueError, "linked parent: clinical"):
                batch.p5_evidence_snapshot(self.root)
        finally:
            source.unlink()
            physical.rename(source)

    def test_report_clis_reject_existing_and_linked_outputs(self):
        old = self.root / "historical.json"
        old.write_bytes(b"sealed synthetic historical report\n")
        linked = self.root / "historical-link.json"
        linked.symlink_to(old)
        modes = (
            (audit.main, ["--output"], patch.object(audit, "audit_p5_lesion_type_readonly", return_value={"schema": "new"})),
            (audit.main, ["--corrections-only", "--output"], patch.object(audit, "build_p5_correction_report", return_value={"schema": "new"})),
            (ood.main, ["--output"], patch.object(ood, "audit_p4_ood_input_contracts", return_value={"part": "a"})),
        )
        for main, args, first_patch in modes:
            for output in (old, linked):
                with self.subTest(main=main.__module__, args=args, output=output.name), first_patch:
                    second = patch.object(ood, "audit_p5_classification_feasibility", return_value={"part": "c"}) if main is ood.main else nullcontext()
                    with second, redirect_stdout(io.StringIO()), self.assertRaises(P5AuditError):
                        main([*args, str(output)])
                    self.assertEqual(old.read_bytes(), b"sealed synthetic historical report\n")


if __name__ == "__main__":
    unittest.main()
