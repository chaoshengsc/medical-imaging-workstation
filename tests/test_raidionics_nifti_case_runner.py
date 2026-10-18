"""Synthetic native-NIfTI candidate tests; never touch real cases or weights."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import nibabel as nib
import numpy as np

from experiments import raidionics_nifti_case_runner as runner
from experiments import raidionics_nifti_intent as nifti
from tests import test_raidionics_nifti_intent as fixture_module


class NativeCandidateTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture_module.NiftiIntentTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def synthetic_worker(self, _stage, job_path):
        """Carry only synthetic fixture pins into the isolated child process."""
        names = ("ARCHIVE_MD5", "ARCHIVE_BYTES", "ACQUISITION_RECEIPT_SHA256", "HEADER_MANIFEST_SHA256")
        setup = "\n".join(f"nifti.{name} = {getattr(nifti, name)!r}" for name in names)
        code = ("import sys\nfrom experiments import raidionics_nifti_intent as nifti\n" + setup
                + "\nfrom experiments import raidionics_nifti_case_runner as runner\n"
                + "raise SystemExit(runner._worker(sys.argv[1]))\n")
        return [sys.executable, "-c", code, str(job_path)]

    def test_native_las_affine_and_source_grid_round_trip(self):
        case = self.fixture
        output = case.root / "candidate"
        result = runner._candidate(case.intent, output)
        checked = runner._verify_candidate(case.intent, output, result)
        self.assertEqual(checked["binding"], result["binding"])
        self.assertEqual(result["mask_nbytes"], 12 * 14 * 10)
        self.assertEqual(result["patch_count"], 4)
        self.assertNotEqual(result["binding"]["native_sha256"], result["binding"]["model_image_sha256"])
        self.assertEqual(nib.aff2axcodes(np.asarray(result["affine_ras"])), ("A", "L", "S"))
        self.assertEqual(result["mode"], "fake")
        self.assertEqual(result["real_forward_count"], 0)

    def test_source_role_and_archive_tamper_reject(self):
        case = self.fixture
        result = runner._candidate(case.intent, case.root / "candidate")
        role_path = Path(case.intent.payload["role_record"]["path"])
        role = json.loads(role_path.read_text())
        role["role"] = "gtv"
        role_path.write_bytes(nifti._json_bytes(role))
        with self.assertRaises(ValueError):
            runner._verify_candidate(case.intent, case.root / "candidate", result)

    def test_mask_bytes_and_geometry_tamper_reject(self):
        case = self.fixture
        output = case.root / "candidate"
        result = runner._candidate(case.intent, output)
        path = output / "candidate.nii"
        image = nib.load(path)
        mask = np.asanyarray(image.dataobj).astype(np.uint8)
        mask[0, 0, 0] ^= 1
        nib.save(nib.Nifti1Image(mask, image.affine), path)
        with self.assertRaisesRegex(ValueError, "bytes changed"):
            runner._verify_candidate(case.intent, output, result)
        result = runner._candidate(case.intent, case.root / "candidate-2")
        changed = dict(result, affine_ras=np.eye(4).tolist())
        with self.assertRaisesRegex(ValueError, "receipt contract"):
            runner._verify_candidate(case.intent, case.root / "candidate-2", changed)

    def test_provider_metadata_and_exact_conversion_reject(self):
        fake = runner.pinned.FakeSession()
        with patch.object(fake, "get_providers", return_value=["CUDAExecutionProvider"]):
            with self.assertRaisesRegex(ValueError, "CPU provider"):
                runner._candidate(self.fixture.intent, self.fixture.root / "bad-provider", session=fake)
        wrong = self.fixture.write("precision_t1c.nii.gz",
            np.arange(12 * 14 * 10, dtype=np.int32).reshape(12, 14, 10) + 2**25)
        intent = self.fixture.capture(wrong)
        # Values above 2**24 need not all be exactly representable in float32.
        with self.assertRaisesRegex(ValueError, "lossy"):
            runner._source(intent)

    def test_real_handle_rejected_before_preparation_or_forward(self):
        fake = runner.pinned.FakeSession()
        handle = runner.pinned.RealSessionHandle(fake, {})
        with patch.object(runner, "_prepare", side_effect=AssertionError("must not prepare")):
            with self.assertRaisesRegex(ValueError, "fake-only"):
                runner._candidate(self.fixture.intent, self.fixture.root / "forbidden", session=handle)
        self.assertEqual(fake.calls, [])
        self.assertFalse((self.fixture.root / "forbidden").exists())

        class ForwardOverride(runner.pinned.FakeSession):
            def run(self, outputs, feeds):
                raise AssertionError("overridden forward must never run")

        subclass = ForwardOverride()
        with patch.object(runner, "_prepare", side_effect=AssertionError("must not read source")):
            with self.assertRaisesRegex(ValueError, "exact-fake-only"):
                runner._candidate(self.fixture.intent, self.fixture.root / "subclass-forbidden",
                                  session=subclass)
        self.assertEqual(subclass.calls, [])
        self.assertFalse((self.fixture.root / "subclass-forbidden").exists())

    def test_compute_rejects_every_changed_prepare_field_before_forward(self):
        prepared = runner._prepare(self.fixture.intent)
        receipt = runner._prepare_claim(prepared)
        for field in ("resampled_shape", "normalized_sha256", "pinned_source_sha256",
                      "crop_bbox", "foreground_affine_ras", "resampled_affine_ras"):
            with self.subTest(field=field):
                changed = list(prepared)
                if field == "resampled_shape":
                    changed[4] = SimpleNamespace(shape=(1, 2, 3), affine=prepared[4].affine,
                                                 header=prepared[4].header)
                elif field == "normalized_sha256":
                    changed[5] = prepared[5].copy()
                    changed[5][0, 0, 0] += np.float32(0.125)
                elif field == "pinned_source_sha256":
                    changed[7] = "0" * 64
                elif field == "crop_bbox":
                    changed[3] = [prepared[3][0] + 1, *prepared[3][1:]]
                elif field == "foreground_affine_ras":
                    affine = prepared[2].affine.copy()
                    affine[0, 3] += 1
                    changed[2] = SimpleNamespace(shape=prepared[2].shape, affine=affine)
                else:
                    affine = prepared[4].affine.copy()
                    affine[1, 3] += 1
                    changed[4] = SimpleNamespace(shape=prepared[4].shape, affine=affine,
                                                 header=prepared[4].header)
                fake = runner.pinned.FakeSession()
                with patch.object(runner, "_prepare", return_value=tuple(changed)):
                    with self.assertRaisesRegex(ValueError, "preparation differs"):
                        runner._candidate(self.fixture.intent, self.fixture.root / f"changed-{field}",
                                          session=fake, expected_prepare=receipt)
                self.assertEqual(fake.calls, [])

    def test_pinned_reconstruction_restores_exact_source_ijk_after_crop(self):
        functions, _ = runner.pinned.load_functions()
        values = np.zeros((12, 14, 10), dtype=np.float32)
        values[3:8, 4:10, 2:7] = np.arange(150, dtype=np.float32).reshape(5, 6, 5) + 300
        source_ijk = np.array((5, 6, 4))
        cases = (
            (np.diag((1., 1., 1., 1.)), (5, 6, 5), (2, 2, 2)),
            (np.diag((-1., 1., 1., 1.)), (5, 6, 5), (2, 2, 2)),
            (np.array(((0, -1, 0, 17), (1, 0, 0, -31), (0, 0, 1, 8), (0, 0, 0, 1)), dtype=float),
             (6, 5, 5), (3, 2, 2)),
            (np.diag((2., 1., 3., 1.)), (9, 6, 13), (4, 2, 6)),
            (np.diag((-2., 1., 3., 1.)), (9, 6, 13), (4, 2, 6)),
            (np.array(((0, -1, 0, 17), (2, 0, 0, -31), (0, 0, 3, 8), (0, 0, 0, 1)), dtype=float),
             (6, 9, 13), (3, 4, 6)),
        )
        for affine, expected_shape, expected_marker in cases:
            with self.subTest(axis_codes=nib.aff2axcodes(affine), spacing=np.linalg.norm(affine[:3, :3], axis=0)):
                original = nib.Nifti1Image(values, affine)
                foreground, bbox, resampled, _ = runner.pinned.preprocess_image(original, functions)
                self.assertEqual(bbox, [3, 4, 2, 8, 10, 7])
                self.assertEqual(resampled.shape, expected_shape)
                np.testing.assert_allclose(resampled.header.get_zooms()[:3], (1., 1., 1.), atol=1e-6)
                crop_ijk = source_ijk - np.asarray(bbox[:3])
                marker = np.linalg.inv(resampled.affine) @ foreground.affine @ np.r_[crop_ijk, 1]
                marker_ijk = np.rint(marker[:3]).astype(int)
                np.testing.assert_allclose(marker[:3], marker_ijk, atol=1e-7)
                np.testing.assert_array_equal(marker_ijk, expected_marker)
                probabilities = np.zeros(resampled.shape + (2,), dtype=np.float32)
                probabilities[..., 0] = 1
                probabilities[tuple(marker_ijk) + (0,)] = 0
                probabilities[tuple(marker_ijk) + (1,)] = 1
                channels = functions["reconstruct_post_predictions"](
                    probabilities, runner._parameters(), bbox, original, foreground, resampled)
                support = np.argwhere(channels[..., 1] == 1)
                np.testing.assert_array_equal(support, source_ijk[None, :])
                self.assertEqual(int(np.count_nonzero(channels[..., 1])), 1)

    def test_supervised_fake_three_stages(self):
        case = self.fixture
        artifact_root = case.root / "artifacts"
        artifact_root.mkdir()
        with patch.object(runner.control, "ARTIFACT_ROOT", artifact_root):
            accepted = runner.supervise_fake(intent=case.intent, run_dir=artifact_root / "accepted",
                python=sys.executable, sampler=lambda _pgid, _timeout: 1024,
                command_factory=self.synthetic_worker)
            self.assertEqual(accepted["status"], runner.SUCCESS)
            self.assertEqual([s["stage"] for s in accepted["stages"]], ["prepare", "compute", "verify"])
            self.assertEqual(len({s["pgid"] for s in accepted["stages"]}), 3)
            for stage in accepted["stages"]:
                self.assertGreater(stage["post_go_rss_sample_count"], 0)
                self.assertTrue(stage["cleanup"]["process_group_absent"])
        for path in (artifact_root / "accepted").glob("*.json"):
            self.assertNotIn(str(case.image_path), path.read_text())
            self.assertNotIn("_gtv", path.read_text())

    def test_monitor_failure_and_budget_reject(self):
        case = self.fixture
        artifact_root = case.root / "artifacts"
        artifact_root.mkdir()
        with patch.object(runner.control, "ARTIFACT_ROOT", artifact_root):
            failed = runner.supervise_fake(intent=case.intent, run_dir=artifact_root / "monitor-failed",
                python=sys.executable, sampler=lambda _pgid, _timeout: None)
            self.assertFalse(failed["overall_accepted"])
            self.assertTrue(failed["stages"][0]["cleanup"]["process_group_absent"])
            calls = 0

            def missing_post_go(_pgid, _timeout):
                nonlocal calls
                calls += 1
                return 1024 if calls == 1 else None

            missing = runner.supervise_fake(intent=case.intent, run_dir=artifact_root / "missing-post-go",
                python=sys.executable, sampler=missing_post_go, command_factory=self.synthetic_worker)
            self.assertFalse(missing["overall_accepted"])
            self.assertTrue(missing["stages"][0]["go_sent"])
            self.assertEqual(missing["stages"][0]["post_go_rss_sample_count"], 0)
            self.assertTrue(missing["stages"][0]["cleanup"]["process_group_absent"])
            timed = runner.supervise_fake(intent=case.intent, run_dir=artifact_root / "timed-out",
                python=sys.executable, timeout=.001, sampler=lambda _pgid, _timeout: 1024)
            self.assertEqual(timed["status"], "time_out")
            self.assertTrue(timed["stages"][0]["cleanup"]["process_group_absent"])
            with self.assertRaises(ValueError):
                runner.supervise_fake(intent=case.intent, run_dir=artifact_root / "too-long",
                    python=sys.executable, timeout=901)


if __name__ == "__main__":
    unittest.main()
