"""Tests for multi-edition capability gates, portable/frozen paths, and Windows packaging."""

from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

import app_paths  # noqa: E402
import edition  # noqa: E402
import main as main_mod  # noqa: E402
import recon  # noqa: E402
from tools import build_windows  # noqa: E402
from tools.generate_demo_dicom import generate_demo_dicom  # noqa: E402


def _get_app() -> QApplication:
    return QApplication.instance() or QApplication([])


class AppPathsTests(unittest.TestCase):
    def test_source_mode_defaults(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUI_PORTABLE", None)
            os.environ.pop("MUI_PROJECT_SETTINGS_INI", None)
            with patch.object(sys, "frozen", False, create=True):
                self.assertFalse(app_paths.is_frozen())
                self.assertEqual(app_paths.bundle_root(), ROOT)
                self.assertEqual(app_paths.exe_dir(), ROOT)
                self.assertEqual(app_paths.user_data_root(), ROOT)
                self.assertIsNone(app_paths.default_settings_ini())
                self.assertTrue(app_paths.resource_path("style.qss").endswith("style.qss"))

    def test_frozen_portable_writable_and_readonly_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            meipass = base / "_internal"
            exe_dir = base / "app"
            meipass.mkdir()
            exe_dir.mkdir()
            (exe_dir / "portable.flag").write_text("portable=1\n", encoding="utf-8")
            fake_exe = exe_dir / "MUI.exe"
            fake_exe.write_text("", encoding="utf-8")

            with patch.object(sys, "frozen", True, create=True), \
                 patch.object(sys, "_MEIPASS", str(meipass), create=True), \
                 patch.object(sys, "executable", str(fake_exe)):
                self.assertTrue(app_paths.is_frozen())
                self.assertTrue(app_paths.is_portable_mode())
                self.assertEqual(app_paths.bundle_root(), meipass.resolve())
                self.assertEqual(app_paths.exe_dir(), exe_dir.resolve())
                self.assertEqual(app_paths.user_data_root(), (exe_dir / "user_data").resolve())
                self.assertEqual(
                    app_paths.default_settings_ini(),
                    str((exe_dir / "user_data" / "settings.ini").resolve()),
                )

                with patch.object(app_paths, "_dir_writable", return_value=False):
                    fallback = app_paths.user_data_root()
                    self.assertEqual(fallback, app_paths._os_local_data_dir())

    def test_settings_ini_override_and_demo_dicom_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ini_path = os.path.join(td, "custom.ini")
            with patch.dict(os.environ, {"MUI_PROJECT_SETTINGS_INI": ini_path}):
                self.assertEqual(app_paths.default_settings_ini(), os.path.abspath(ini_path))

            exe_dir = Path(td) / "pkg"
            exe_dir.mkdir()
            with patch.object(app_paths, "exe_dir", return_value=exe_dir), \
                 patch.object(app_paths, "bundle_root", return_value=exe_dir):
                self.assertIsNone(app_paths.demo_dicom_dir())
                demo = exe_dir / "demo_dicom"
                generate_demo_dicom(demo, slices=4)
                self.assertEqual(app_paths.demo_dicom_dir(), str(demo))


class ReconWorkerHashTests(unittest.TestCase):
    def test_worker_hash_fallback_when_source_unavailable(self) -> None:
        with patch.object(recon.inspect, "getsource", side_effect=OSError("no source")):
            digest = recon._compute_worker_hash()
        self.assertEqual(len(digest), 8)
        self.assertTrue(all(ch in "0123456789abcdef" for ch in digest))


class EditionResolutionTests(unittest.TestCase):
    def test_resolve_precedence_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td)
            (cfg_dir / "edition.json").write_text(
                json.dumps({"edition": "recon-lab"}), encoding="utf-8"
            )
            with patch.object(app_paths, "exe_dir", return_value=cfg_dir), \
                 patch.object(app_paths, "bundle_root", return_value=cfg_dir):
                with patch.dict(os.environ, {"MUI_EDITION": "clinical-lite"}):
                    self.assertEqual(edition.resolve_edition("pro-offline").edition_id, "pro-offline")
                    self.assertEqual(edition.resolve_edition().edition_id, "clinical-lite")
                env_clean = {k: v for k, v in os.environ.items() if k != "MUI_EDITION"}
                with patch.dict(os.environ, env_clean, clear=True):
                    self.assertEqual(edition.resolve_edition().edition_id, "recon-lab")

        with self.assertRaises(ValueError):
            edition.resolve_edition("unknown-edition")


class EditionGuiTests(unittest.TestCase):
    def _create_viewer(self, edition_id: str, td: str, *, demo_dir: Path | None = None):
        _get_app()
        ini = os.path.join(td, f"{edition_id}.ini")
        env = {"MUI_PROJECT_SETTINGS_INI": ini}
        with patch.dict(os.environ, env), \
             patch.object(app_paths, "demo_dicom_dir", return_value=str(demo_dir) if demo_dir else None):
            viewer = main_mod.MedicalViewer(
                project_dir=os.path.join(td, f"proj_{edition_id}"),
                autosave=False,
                restore_recent=False,
                edition=edition_id,
            )
        return viewer

    def test_pro_offline_demo_load_and_bilingual(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            demo_dir = Path(td) / "demo_dicom"
            generate_demo_dicom(demo_dir, slices=8)
            viewer = self._create_viewer("pro-offline", td, demo_dir=demo_dir)
            try:
                self.assertEqual(viewer.edition.edition_id, "pro-offline")
                self.assertTrue(viewer.tabs.isTabVisible(0))
                self.assertTrue(viewer.tabs.isTabVisible(1))
                self.assertFalse(viewer.btn_load_demo.isHidden())
                with patch.object(app_paths, "demo_dicom_dir", return_value=str(demo_dir)):
                    viewer.load_demo_dicom()
                self.assertIsNotNone(viewer.volume_hu)
                viewer.toggle_language()
                self.assertIn("Offline Edition", viewer.windowTitle())
                viewer.toggle_language()
                self.assertIn("全功能离线演示版", viewer.windowTitle())
            finally:
                viewer._invalidate_running_ai()
                viewer.close()
                viewer.deleteLater()

    def test_clinical_lite_gates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            demo_dir = Path(td) / "demo_dicom"
            generate_demo_dicom(demo_dir, slices=8)
            viewer = self._create_viewer("clinical-lite", td, demo_dir=demo_dir)
            try:
                self.assertTrue(viewer.tabs.isTabVisible(0))
                self.assertFalse(viewer.tabs.isTabVisible(1))
                self.assertFalse(viewer.btn_series_registration.isEnabled())
                self.assertFalse(viewer.start_series_registration())
                with patch.object(app_paths, "demo_dicom_dir", return_value=str(demo_dir)):
                    viewer.load_demo_dicom()
                self.assertIsNotNone(viewer.ai_thread)
                self.assertEqual(viewer.ai_thread.model_path, "")
                viewer.toggle_language()
                self.assertIn("Clinical Lite", viewer.windowTitle())
            finally:
                viewer._invalidate_running_ai()
                viewer.close()
                viewer.deleteLater()

    def test_recon_lab_auto_enters_recon_and_runs_fbp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            viewer = self._create_viewer("recon-lab", td)
            try:
                self.assertFalse(viewer.tabs.isTabVisible(0))
                self.assertTrue(viewer.tabs.isTabVisible(1))
                self.assertTrue(viewer.recon_mode_active)
                self.assertIsNotNone(viewer._phantom_img)
                self.assertTrue(viewer.btn_save_proj.isHidden())
                self.assertTrue(viewer.tool_btns["btn_ptr"].isHidden())
                viewer.generate_sinogram()
                self.assertIsNotNone(viewer.current_sinogram)
                viewer.run_fbp()
                self.assertIsNotNone(viewer._last_recon_img)
                viewer.toggle_language()
                self.assertIn("Recon Lab", viewer.windowTitle())
            finally:
                viewer.close()
                viewer.deleteLater()

    def test_run_smoke_test_all_editions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            demo_dir = Path(td) / "demo_dicom"
            generate_demo_dicom(demo_dir, slices=8)
            for ed_id in ("pro-offline", "clinical-lite", "recon-lab"):
                viewer = self._create_viewer(ed_id, td, demo_dir=demo_dir)
                out_json = Path(td) / f"smoke_{ed_id}.json"
                with patch.object(app_paths, "demo_dicom_dir", return_value=str(demo_dir)):
                    rc = main_mod.run_smoke_test(viewer, str(out_json))
                viewer.deleteLater()
                self.assertEqual(rc, 0, f"smoke test failed for {ed_id}")
                receipt = json.loads(out_json.read_text(encoding="utf-8"))
                self.assertTrue(receipt["ok"])
                self.assertEqual(receipt["edition_id"], ed_id)


class WindowsBuildDryRunTests(unittest.TestCase):
    def test_desktop_closure_matches_build_whitelist(self) -> None:
        prod = {p.stem for p in ROOT.glob("*.py") if p.is_file()}
        ui_mods = {
            f"workstation_ui.{p.stem}"
            for p in (ROOT / "workstation_ui").glob("*.py")
            if p.stem != "__init__"
        }
        sources = {m: f"{m}.py" for m in prod}
        sources.update({m: m.replace(".", "/") + ".py" for m in ui_mods})
        sources["workstation_ui"] = "workstation_ui/__init__.py"

        deps: dict[str, set[str]] = {}
        for mod, rel in sources.items():
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            names: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names.update(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names.add(node.module)
            roots = {name.split(".")[0] for name in names}
            deps[mod] = (roots & prod) | (roots & {"workstation_ui"}) | (names & ui_mods)

        seen = {"main"}
        queue = ["main"]
        while queue:
            cur = queue.pop()
            for nxt in deps.get(cur, set()) - seen:
                seen.add(nxt)
                queue.append(nxt)

        top = tuple(sorted(x for x in seen if "." not in x and x != "workstation_ui"))
        ui = tuple(sorted(x.split(".", 1)[1] for x in seen if x.startswith("workstation_ui.")))
        self.assertEqual(top, build_windows.DESKTOP_TOP_MODULES)
        self.assertEqual(ui, build_windows.DESKTOP_UI_SUBMODULES)

    def test_dry_run_all_editions_and_audit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "dist"
            rc = build_windows.main([
                "--edition", "all",
                "--cython-mode", "core",
                "--output-dir", str(out),
                "--dry-run",
            ])
            self.assertEqual(rc, 0)
            for ed_id, recipe in build_windows.BUILD_RECIPES.items():
                plan_file = out / f"{recipe.package_name}.build_plan.json"
                self.assertTrue(plan_file.is_file(), f"missing plan for {ed_id}")
                plan = json.loads(plan_file.read_text(encoding="utf-8"))
                self.assertEqual(plan["edition_id"], ed_id)
                for forbidden in ("p5_data_pipeline", "vs_seg_t1_supervisor", "experiments", "tests"):
                    self.assertIn(forbidden, plan["excluded_modules"])
                    self.assertNotIn(forbidden, plan["desktop_top_modules"])

            # Verify audit_package_directory rejects leaked research script or non-demo DICOM
            pkg = Path(td) / "pkg"
            pkg.mkdir()
            (pkg / "edition.json").write_text('{"edition": "clinical-lite"}', encoding="utf-8")
            (pkg / "portable.flag").write_text("portable=1\n", encoding="utf-8")
            (pkg / "LICENSE").write_text("lic", encoding="utf-8")
            (pkg / "licenses").mkdir()
            for lic_name in ("APACHE-2.0.txt", "LGPL-3.0.txt", "GPL-3.0.txt", "LGPL-3.0-NOTICE.txt"):
                (pkg / "licenses" / lic_name).write_text(lic_name, encoding="utf-8")
            recipe = build_windows.BUILD_RECIPES["clinical-lite"]
            # Whitelisted model-card summaries and pydicom's built-in palette/charset fixtures pass audit
            (pkg / "_internal" / "experiments" / "results").mkdir(parents=True)
            (pkg / "_internal" / "experiments" / "results" / "seg_dice.csv").write_text("a,b\n", encoding="utf-8")
            (pkg / "_internal" / "pydicom" / "data" / "palettes").mkdir(parents=True)
            (pkg / "_internal" / "pydicom" / "data" / "palettes" / "pet.dcm").write_bytes(b"DICM")
            self.assertEqual(build_windows.audit_package_directory(pkg, recipe), [])
            # Arbitrary experiments scripts, non-demo DICOMs, or commercial Qt license text fail strictly
            (pkg / "licenses" / "LicenseRef-Qt-Commercial.txt").write_text("commercial", encoding="utf-8")
            (pkg / "_internal" / "experiments" / "leak.py").write_text("", encoding="utf-8")
            (pkg / "p5_leak.py").write_text("", encoding="utf-8")
            (pkg / "patient.dcm").write_bytes(b"DICM")
            errors = build_windows.audit_package_directory(pkg, recipe)
            self.assertTrue(any("LicenseRef-Qt-Commercial.txt" in e for e in errors))
            self.assertTrue(any("forbidden directory" in e for e in errors))
            self.assertTrue(any("forbidden research script" in e for e in errors))
            self.assertTrue(any("non-demo DICOM" in e for e in errors))

    def test_pyinstaller_cmd_and_workflow_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cmd = build_windows._build_pyinstaller_command(
                build_windows.BUILD_RECIPES["pro-offline"],
                tmp / "stage",
                tmp / "dist",
                tmp / "work",
                tmp / "spec",
                ROOT / "models",
            )
            for mod in ("scipy.sparse", "scipy.sparse.csgraph", "scipy.optimize"):
                self.assertIn(mod, cmd)

        # Optional recon_dl weights: missing optional weights pass audit and explain degradation;
        # missing required organs.onnx.data in pro-offline still fails strictly when not dry_run.
        recon_recipe = build_windows.BUILD_RECIPES["recon-lab"]
        pro_recipe = build_windows.BUILD_RECIPES["pro-offline"]
        self.assertIn("models/recon_dl_v20.onnx.data", recon_recipe.optional_weights)
        self.assertEqual(recon_recipe.required_weights, ())
        self.assertEqual(pro_recipe.required_weights, ("models/organs.onnx.data",))
        readme_no_dl = build_windows.build_readme_text(recon_recipe, bundled_optional=())
        self.assertIn("未随本包发布", readme_no_dl)
        with tempfile.TemporaryDirectory() as td:
            empty_models = Path(td) / "models"
            empty_models.mkdir()
            (empty_models / "CHECKSUMS.sha256").write_text(
                (ROOT / "models" / "CHECKSUMS.sha256").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (empty_models / "organs.onnx").write_bytes((ROOT / "models" / "organs.onnx").read_bytes())
            (empty_models / "recon_dl_v20.onnx").write_bytes((ROOT / "models" / "recon_dl_v20.onnx").read_bytes())
            with self.assertRaises(FileNotFoundError):
                build_windows._ensure_models_verified(
                    pro_recipe, empty_models, fetch_models=False, dry_run=False
                )
            status, bundled = build_windows._ensure_models_verified(
                recon_recipe, empty_models, fetch_models=False, dry_run=False
            )
            self.assertEqual(bundled, ())
            self.assertTrue(status["models/recon_dl_v20.onnx.data"].startswith("OPTIONAL_MISSING"))

        wf_path = ROOT / ".github" / "workflows" / "build-windows.yml"
        self.assertTrue(wf_path.is_file(), "missing .github/workflows/build-windows.yml")
        wf_text = wf_path.read_text(encoding="utf-8")
        for token in (
            "workflow_dispatch:",
            "windows-latest",
            "ilammy/msvc-dev-cmd",
            "tools/build_windows.py",
            "--smoke-test",
            "actions/upload-artifact",
        ):
            self.assertIn(token, wf_text)


if __name__ == "__main__":
    unittest.main()
