"""Oracle/capability regressions that work without the ignored source cache."""

import ast
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

SCRIPT = Path(__file__).resolve().parents[1] / "experiments" / "raidionics_geometry_probe.py"
SPEC = importlib.util.spec_from_file_location("raidionics_geometry_probe", SCRIPT)
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)


class GeometryOracleTests(unittest.TestCase):
    def setUp(self):
        _, self.markers = probe.phantom()
        self.affine = probe.affine_for("oblique")

    def test_oblique_is_not_rejected(self):
        result = probe.grid_oracle(
            self.markers, self.affine, self.markers > 0, self.affine.copy(), exact=True
        )
        self.assertTrue(result["accepted"])
        self.assertEqual(result["checker_exit_status"], 0)
        self.assertEqual([m["world_error_mm"] for m in result["landmarks"]], [0, 0, 0])

    def test_same_voxels_changed_affine_rejected(self):
        bad_affine = self.affine.copy()
        bad_affine[0, 1] += 0.5
        result = probe.grid_oracle(
            self.markers, self.affine, self.markers > 0, bad_affine, exact=False
        )
        self.assertFalse(result["accepted"])
        self.assertTrue(result["voxel_exact_equal"])
        self.assertIn("source_affine_mismatch", result["errors"])
        self.assertEqual(result["checker_exit_status"], 2)

    def test_wrong_axis_and_lost_crop_offset_rejected(self):
        mask = self.markers > 0
        wrong_axis = mask[:, ::-1, :].copy()
        shifted = np.zeros(mask.shape, dtype=bool)
        shifted[:24, :26, :23] = mask[3:27, 4:30, 2:25]
        for actual in (wrong_axis, shifted):
            with self.subTest(actual=actual.sum()):
                result = probe.grid_oracle(
                    self.markers, self.affine, actual, self.affine, exact=False
                )
                self.assertFalse(result["accepted"])
                self.assertEqual(result["checker_exit_status"], 2)
                self.assertTrue(any("position_or_axis" in e for e in result["errors"]))

    def test_lost_or_merged_marker_rejected(self):
        actual = self.markers > 0
        actual[self.markers == 1] = False
        result = probe.grid_oracle(self.markers, self.affine, actual, self.affine, exact=False)
        self.assertFalse(result["accepted"])
        self.assertIn("marker_lost_or_merged_or_fragmented", result["errors"])

    def test_position_error_exceeding_prefixed_tolerance_rejected(self):
        # Translation affects world coordinates with no loss of any components.
        affine = self.affine.copy()
        affine[:3, 3] += (10, 0, 0)
        result = probe.grid_oracle(self.markers, self.affine, self.markers > 0, affine, exact=False)
        self.assertEqual(result["component_count"], 3)
        self.assertEqual(sum("position_or_axis" in e for e in result["errors"]), 3)


class SourceExtractionTests(unittest.TestCase):
    def test_ast_rejects_side_effect_capabilities(self):
        snippets = (
            "def f():\n import os",
            "def f():\n open('bad', 'w')",
            "def f():\n eval('1')",
            "def f():\n x.__class__",
            "@danger\ndef f():\n return 1",
            "def f():\n input()",
        )
        for source in snippets:
            with self.subTest(source=source), self.assertRaises(ValueError):
                probe.validate_node(ast.parse(source).body[0])

    def test_ast_accepts_array_named_input(self):
        probe.validate_node(ast.parse("def resize(input):\n return input.shape").body[0])

    def test_manifest_cannot_authorize_modified_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relative = next(iter(probe.ALLOWLIST))
            raw = b"raise RuntimeError('must never execute')\n"
            path = root / relative
            path.parent.mkdir(parents=True)
            path.write_bytes(raw)
            (root / "source_manifest.json").write_text(
                json.dumps(
                    {
                        "commit": probe.SOURCE_SHA,
                        "files": [{"path": relative, "sha256": hashlib.sha256(raw).hexdigest()}],
                    }
                )
            )
            with self.assertRaisesRegex(ValueError, "pinned source hash mismatch"):
                probe.load_functions(root)

    def test_missing_source_cli_fails_closed_without_installed_backend(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "result.json"
            run = subprocess.run(
                [sys.executable, str(SCRIPT), "--source-root", directory, "--output", str(output)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
            report = json.loads(output.read_text())
            self.assertEqual(report["exit_status"], 2)
            self.assertIn("source_manifest.json", report["error"])


if __name__ == "__main__":
    unittest.main()
