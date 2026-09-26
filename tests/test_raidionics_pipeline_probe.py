"""Deterministic checker/protocol tests; no ignored backend cache required."""
import ast
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from experiments import raidionics_pipeline_probe as probe

SCRIPT = Path(probe.__file__)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.source = np.arange(9 * 11 * 13, dtype=np.float32).reshape(9, 11, 13)
        angle = np.deg2rad(21)
        self.affine = np.eye(4)
        self.affine[:3, :3] = np.array([[np.cos(angle), -np.sin(angle), 0],
                                      [np.sin(angle), np.cos(angle), 0], [0, 0, 1]]) @ np.diag([1.4, 1.8, 2.2])
        self.affine[:3, 3] = [41, -73, 19]
        self.bridge = probe.prepare_bridge(self.source, self.affine, "synthetic-fixture")

    def restore(self, mask=None, affine=None, source=None, source_affine=None, identity=None, binding=None):
        return probe.restore_bridge(
            self.bridge["array_xyz"] > 500 if mask is None else mask,
            self.bridge["affine_ras"] if affine is None else affine,
            self.bridge, self.source if source is None else source,
            self.affine if source_affine is None else source_affine,
            "synthetic-fixture" if identity is None else identity,
            self.bridge["binding"] if binding is None else binding)

    def test_oblique_signed_axis_bridges_and_inverse_preserve_full_source_grid(self):
        for axes in ((0, 1, 2), (2, 0, 1)):
            for signs in ((1, 1, 1), (-1, 1, -1)):
                affine = self.affine.copy()
                affine[:3, :3] = affine[:3, :3][:, axes] * signs
                bridge = probe.prepare_bridge(self.source, affine, "synthetic-fixture")
                self.assertTrue(probe.bridge_oracle(self.source, affine, bridge)["accepted"])
                mask, returned = probe.restore_bridge(bridge["array_xyz"] > 500, bridge["affine_ras"], bridge,
                                                     self.source, affine, "synthetic-fixture", bridge["binding"])
                np.testing.assert_array_equal(mask, self.source > 500)
                np.testing.assert_array_equal(returned, affine)
        singleton = np.arange(9, dtype=np.float32).reshape(1, 1, 9)
        prepared = probe.prepare_bridge(singleton, np.eye(4), "singleton")
        before = prepared["array_xyz"].copy()
        singleton[0, 0, 0] = -1
        np.testing.assert_array_equal(prepared["array_xyz"], before)
        self.assertFalse(np.shares_memory(singleton, prepared["array_xyz"]))
        self.assertTrue(singleton.flags.writeable)
        self.assertFalse(self.bridge["array_xyz"].flags.writeable)
        self.assertFalse(self.bridge["affine_ras"].flags.writeable)

    def test_changed_source_identity_content_full_affine_binding_and_request_rejected(self):
        changed_content = self.source.copy()
        changed_content[0, 0, 0] += 1
        translated = self.affine.copy()
        translated[0, 3] += 1
        homogeneous = self.affine.copy()
        homogeneous[3, 0] = 1
        for kwargs in ({"source": changed_content}, {"identity": "different"},
                       {"source_affine": translated}, {"source_affine": homogeneous},
                       {"binding": "wrong"}):
            with self.subTest(kwargs=list(kwargs)), self.assertRaises(ValueError):
                self.restore(**kwargs)
        self.bridge["array_xyz"] = self.bridge["array_xyz"][:, ::-1].copy()
        with self.assertRaisesRegex(ValueError, "bridge_request_mismatch"):
            self.restore()

    def test_shape_nonbinary_handedness_and_shear_rejected(self):
        for kwargs in ({"mask": np.zeros((2, 3, 4))}, {"mask": self.bridge["array_xyz"]},
                       {"affine": self.affine}):
            with self.subTest(kwargs=list(kwargs)), self.assertRaises(ValueError):
                self.restore(**kwargs)
        sheared = self.affine.copy()
        sheared[0, 1] += 0.4
        with self.assertRaisesRegex(ValueError, "sheared"):
            probe.prepare_bridge(self.source, sheared, "synthetic-fixture")


class StitchTests(unittest.TestCase):
    def test_independent_padding_boundary_count_and_fake_main_aux_protocol(self):
        # Literal expected starts include the duplicate terminal start for an odd deficit.
        pads, padded, boxes = probe.patch_plan((159, 160, 161))
        self.assertEqual(pads, (1, 0, 0))
        self.assertEqual(padded, (161, 160, 161))
        self.assertEqual(boxes, [(0, 0, 0), (0, 0, 1), (1, 0, 0), (1, 0, 1)])
        self.assertEqual(probe.patch_plan((23, 28, 17))[0], (69, 66, 72))
        scalar = probe.coordinate_data((7, 8, 9))
        data = scalar[None, ..., None]
        fake = probe.FakeSession(data, [(0, 0, 0)], patch=(7, 8, 9))
        main, aux = fake.run(None, {"input": data})
        np.testing.assert_allclose(main[..., 1], scalar[None] + .02, atol=1e-7)
        self.assertTrue(np.all(aux == np.float32(.99)))
        with self.assertRaises(ValueError):
            fake.run(["main"], {"input": data})

    def test_max_overlap_and_sentinel_checker_known_good_and_bad(self):
        # Two windows along X: [0:4], [2:6]. Derive literal first/last call map.
        shape, patch_size = (6, 4, 4), (4, 4, 4)
        scalar = probe.coordinate_data(shape)
        first = np.ones(shape, dtype=np.float32)
        first[4:] = 2
        last = np.ones(shape, dtype=np.float32)
        last[2:] = 2
        good = np.stack((1 - (scalar + first * .02), scalar + last * .02), axis=-1)
        report = probe.stitch_oracle(shape, good, 2, patch=patch_size)
        self.assertTrue(report["accepted"], report)
        self.assertEqual(report["overlap_voxels"], 32)
        self.assertEqual(report["maximum_coverage"], 2)
        self.assertGreater(report["maximum_channel_sum"], 1)
        for bad, count in ((np.full_like(good, .99), 2), (good, 1), (good.copy(), 2)):
            if bad is not good and np.array_equal(bad, good):
                bad[0, 0, 0] = -100
            self.assertFalse(probe.stitch_oracle(shape, bad, count, patch=patch_size)["accepted"])

    def test_fake_rejects_wrong_edge_data_or_feed_order(self):
        data = probe.coordinate_data((5, 6, 7))[None, ..., None]
        fake = probe.FakeSession(data, [(0, 0, 0)], patch=(5, 6, 7))
        bad = data.copy()
        bad[0, 0, 0, 0, 0] += .1
        with self.assertRaisesRegex(ValueError, "padding/index/order"):
            fake.run(None, {"input": bad})


class NormalizationTests(unittest.TestCase):
    def test_independent_percentile_negative_minmax_and_constant_cases(self):
        volume = np.array([-3, 0, 1, 100], dtype=np.float32).reshape(2, 2, 1)
        # rank=2.99985; interpolation of1..100 gives99.98515.
        clipped = np.array([0, 0, 1, 99.98515], dtype=np.float32).reshape(2, 2, 1)
        normalized = clipped / clipped.max()
        self.assertTrue(probe.normalization_oracle(volume, clipped, normalized)["accepted"])
        self.assertFalse(probe.normalization_oracle(volume, volume, normalized)["accepted"])
        self.assertFalse(probe.normalization_oracle(volume, clipped, normalized[..., ::-1] + .1)["accepted"])
        for value in (0, 7):
            constant = np.full((3, 4, 2), value, dtype=np.float32)
            self.assertTrue(probe.normalization_oracle(constant, constant, constant)["accepted"])


class ExtractionAndCLITests(unittest.TestCase):
    def test_activation_branch_transformation_is_narrow_and_rejects_optional_path(self):
        original = ast.parse('def f(parameters):\n if not parameters.training_activation_layer_included:\n  from forbidden import x\n  return x()\n return 3').body[0]
        with self.assertRaises(ValueError):
            probe.geometry.validate_node(original)
        node = probe.activation_subset(original)
        probe.geometry.validate_node(node)
        namespace = {}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "fixture", "exec"), namespace)
        self.assertEqual(namespace["f"](probe.config()), 3)
        parameters = probe.config()
        parameters.training_activation_layer_included = False
        with self.assertRaisesRegex(ValueError, "outside probe scope"):
            namespace["f"](parameters)
        with self.assertRaises(ValueError):
            probe.activation_subset(ast.parse('def f():\n return 3').body[0])

    def test_source_loader_rejects_manifest_self_authorized_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relative = "raidionicsseg/Inference/predictions.py"
            target = root / relative
            target.parent.mkdir(parents=True)
            raw = b"raise RuntimeError('top-level must not execute')\n"
            target.write_bytes(raw)
            (root / "source_manifest.json").write_text(json.dumps({"files": [{"path": relative, "sha256": hashlib.sha256(raw).hexdigest()}]}))
            with patch.object(probe.geometry, "load_functions", return_value=({}, [])), patch.dict(probe.ALLOWLIST, {relative: ("__run_predictions_patch",)}, clear=True):
                with self.assertRaisesRegex(ValueError, "pinned source hash mismatch"):
                    probe.load_functions(root)

    def test_all_known_bad_cli_cases_exit2_with_explicit_errors_without_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            for case in probe.NEGATIVES:
                output = Path(directory) / (case + ".json")
                run = subprocess.run([sys.executable, str(SCRIPT), "--oracle-only", "--case", case, "--output", str(output)], capture_output=True, text=True)
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                report = json.loads(output.read_text())
                self.assertEqual(report["exit_status"], 2)
                self.assertFalse(report["cases"][0]["accepted"])
                self.assertTrue(report["cases"][0]["errors"])

    def test_cli_control_suite_and_missing_cache_statuses(self):
        with tempfile.TemporaryDirectory() as directory:
            for options, expected in ((["--oracle-only"], 0), (["--source-root", directory], 2)):
                output = Path(directory) / "report.json"
                run = subprocess.run([sys.executable, str(SCRIPT), *options, "--output", str(output)], capture_output=True, text=True)
                self.assertEqual(run.returncode, expected, run.stdout + run.stderr)
                report = json.loads(output.read_text())
                if expected == 2:
                    self.assertIn("source_manifest.json", report["error"])


if __name__ == "__main__":
    unittest.main()
