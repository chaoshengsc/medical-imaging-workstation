"""Build script for portable multi-edition Windows distributions (Cython .pyd + PyInstaller)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from edition import EDITIONS  # noqa: E402
from tools.fetch_models import load_expected_checksums, sha256_file  # noqa: E402

DESKTOP_TOP_MODULES: tuple[str, ...] = (
    "ai_engine",
    "annotation_lab",
    "annotation_state",
    "app_paths",
    "compare_lab",
    "constants",
    "dicom_geometry",
    "edition",
    "followup",
    "graphics_view",
    "help_center",
    "help_topics",
    "interaction",
    "main",
    "mesh3d",
    "model_card",
    "mpr_geometry",
    "project_store",
    "projection",
    "quantify",
    "recon",
    "recon_lab",
    "registration",
    "segmentation",
    "series_registration",
    "study_data",
    "tumor_model_admission",
    "ui_builder",
    "vs_seg_t1_adapter",
    "vs_seg_t1_worker",
    "windowing",
)

DESKTOP_UI_SUBMODULES: tuple[str, ...] = (
    "candidate_task",
    "mesh_preview",
    "object_bundle",
    "object_masks",
    "object_tools",
    "project_save",
    "renal_hypodense_lobe",
    "renal_prior_switch",
    "renal_refinement",
    "renal_terminal_branch",
    "renal_terminal_lobe",
    "renal_terminal_texture",
    "renal_tracking",
    "renal_visible_section",
    "session_state",
)

CORE_CYTHON_TOP_MODULES: tuple[str, ...] = (
    "ai_engine",
    "annotation_state",
    "dicom_geometry",
    "followup",
    "help_topics",
    "mesh3d",
    "model_card",
    "mpr_geometry",
    "project_store",
    "projection",
    "quantify",
    "recon",
    "registration",
    "segmentation",
    "series_registration",
    "study_data",
    "tumor_model_admission",
    "vs_seg_t1_adapter",
    "vs_seg_t1_worker",
    "windowing",
)

EXCLUDED_RESEARCH_MODULES: tuple[str, ...] = (
    "experiments",
    "tests",
    "vs_seg_t1_supervisor",
    "vs_seg_t1_p4_audit",
    "vs_seg_t1_research_adapter",
    "p5_classification_dataset",
    "p5_data_pipeline",
    "p5_data_preparation_and_negative_audit",
    "p5_download_and_prep_vs15",
    "p5_freeze_classification_cohort",
    "p5_generate_audit_and_proposal",
    "p5_lesion_type_audit",
    "p5_ood_and_feasibility",
    "p5_prep_meningioma15",
    "p5_remind_batch",
    "p5_remind_geometry",
)

EXCLUDED_THIRD_PARTY_BASE: tuple[str, ...] = (
    "torch",
    "monai",
    "params",
    "matplotlib",
    "nibabel",
    "PIL",
    "remotezip",
    "onnx",
    "tkinter",
)

MODEL_CARD_FILES: tuple[str, ...] = (
    "seg3d_teacher_summary.json",
    "seg_dice.csv",
    "seg_multi.csv",
    "seg_multi_per_organ.csv",
    "seg_spacing.csv",
    "seg_spacing_fix.csv",
    "seg_spacing_fix_multi.csv",
    "seg_spacing_per_organ.csv",
)

FORBIDDEN_DIR_NAMES = {
    "Annotation_Projects",
    "Exported_Lesions",
    "RIDER_HU_declared",
    "肺癌",
    "experiments",
    "tests",
    "__pycache__",
}


@dataclass(frozen=True)
class BuildRecipe:
    edition_id: str
    package_name: str
    required_models: tuple[str, ...]
    required_weights: tuple[str, ...]
    include_onnxruntime: bool
    include_simpleitk: bool
    include_demo_dicom: bool
    excluded_modules: tuple[str, ...]
    optional_weights: tuple[str, ...] = ()


BUILD_RECIPES: dict[str, BuildRecipe] = {
    "pro-offline": BuildRecipe(
        edition_id="pro-offline",
        package_name="MUI-Pro-Offline-win64",
        required_models=("models/organs.onnx", "models/recon_dl_v20.onnx"),
        required_weights=("models/organs.onnx.data",),
        optional_weights=("models/recon_dl_v20.onnx.data",),
        include_onnxruntime=True,
        include_simpleitk=True,
        include_demo_dicom=True,
        excluded_modules=EXCLUDED_RESEARCH_MODULES + EXCLUDED_THIRD_PARTY_BASE,
    ),
    "clinical-lite": BuildRecipe(
        edition_id="clinical-lite",
        package_name="MUI-Clinical-Lite-win64",
        required_models=(),
        required_weights=(),
        include_onnxruntime=False,
        include_simpleitk=False,
        include_demo_dicom=True,
        excluded_modules=(
            EXCLUDED_RESEARCH_MODULES
            + EXCLUDED_THIRD_PARTY_BASE
            + ("onnxruntime", "SimpleITK")
        ),
    ),
    "recon-lab": BuildRecipe(
        edition_id="recon-lab",
        package_name="MUI-ReconLab-win64",
        required_models=("models/recon_dl_v20.onnx",),
        required_weights=(),
        optional_weights=("models/recon_dl_v20.onnx.data",),
        include_onnxruntime=True,
        include_simpleitk=False,
        include_demo_dicom=False,
        excluded_modules=(
            EXCLUDED_RESEARCH_MODULES
            + EXCLUDED_THIRD_PARTY_BASE
            + ("SimpleITK",)
        ),
    ),
}


def compute_cython_targets(cython_mode: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return (top_modules, ui_submodules) to compile into native .pyd extensions."""
    if cython_mode == "none":
        return (), ()
    if cython_mode == "core":
        return CORE_CYTHON_TOP_MODULES, DESKTOP_UI_SUBMODULES
    if cython_mode == "all":
        top = tuple(m for m in DESKTOP_TOP_MODULES if m != "main")
        return top, DESKTOP_UI_SUBMODULES
    raise ValueError(f"Unsupported cython_mode: {cython_mode!r}")


def build_readme_text(
    recipe: BuildRecipe,
    *,
    bundled_optional: tuple[str, ...] = (),
) -> str:
    """Render concise Chinese user instructions bundled next to MUI.exe."""
    spec = EDITIONS[recipe.edition_id]
    has_recon_dl_weights = "models/recon_dl_v20.onnx.data" in bundled_optional
    lines = [
        f"{spec.title_zh} ({recipe.package_name})",
        "=" * 60,
        "",
        "【免安装运行】",
        "1. 请先将压缩包完整解压到本地文件夹（勿直接在压缩包预览窗口中双击运行）。",
        "2. 双击 MUI.exe 即可启动，无需管理员权限，不写入系统注册表。",
        "3. 默认以绿色便携模式运行，工程与导出目录自动保存在同级的 user_data\\ 下；",
        "   若当前目录不可写（例如只读 U 盘），会自动回退到 %LOCALAPPDATA%\\MedicalImagingWorkstation。",
        "",
        "【内置演示数据与功能范围】",
    ]
    if recipe.include_demo_dicom:
        lines.append("- 启动后可直接点击右侧「加载内置示例 CT」按钮打开纯合成示例 DICOM（不含真实患者数据）。")
    if recipe.edition_id == "pro-offline":
        lines.extend([
            "- 已预置离线多器官分割模型（organs.onnx + organs.onnx.data），全程无需联网。",
            "- 注意：全卷 24 器官 AI 分割在 CPU 上运行，建议本机可用内存 >= 8 GB。",
        ])
        if has_recon_dl_weights:
            lines.append("- 已同时内置 20 视角深度学习重建后处理权重（recon_dl_v20.onnx.data）。")
        else:
            lines.append(
                "- 深度学习重建后处理权重（recon_dl_v20.onnx.data）未随本包发布，对应按钮自动禁用；"
                "若将已校验的 recon_dl_v20.onnx.data 放入 models\\ 目录即可启用。"
            )
    elif recipe.edition_id == "clinical-lite":
        lines.extend([
            "- 本版本专注于临床多平面阅片、手工/连续标注、CT 脂肪评估与三维表面导出。",
            "- 为控制体积，已裁剪 ONNX AI 器官权重与 SimpleITK 三维配准；分割回退为经典肺算法，重建实验室已隐藏。",
        ])
    elif recipe.edition_id == "recon-lab":
        if has_recon_dl_weights:
            lines.append("- 本版本专注于 CT 断层重建教学与实验（FBP/DFR/DMR/ART/SIRT/SART/ASD-POCS + 20视角 DL 后处理）。")
        else:
            lines.extend([
                "- 本版本专注于 CT 断层重建教学与实验（FBP/DFR/DMR/ART/SIRT/SART/ASD-POCS）。",
                "- 深度学习后处理权重（recon_dl_v20.onnx.data）未随本包发布，对应按钮自动禁用；"
                "若将已校验的 recon_dl_v20.onnx.data 放入 models\\ 目录即可启用。",
            ])
        lines.append("- 启动后自动载入内置模体，可直接生成弦图并对比不同重建算法。")
    lines.extend([
        "",
        "【Windows 提示与合规声明】",
        "- 首次运行如遇 Windows SmartScreen 拦截，可点击「更多信息 -> 仍要运行」。",
        "- 本软件仅用于教学与科学研究，未经临床验证，所有分割与测量结果严禁作为临床诊断依据。",
        "- 第三方许可声明详见同目录 THIRD_PARTY_NOTICES.md 与 licenses\\ 目录。",
        "",
    ])
    return "\n".join(lines)


_LGPL_NOTICE_TEXT = (
    "This Windows portable bundle dynamically links PySide6 and Qt6 under LGPL-3.0-only.\n"
    "The full, unmodified texts of LGPL-3.0 and GPL-3.0 are included in licenses\\LGPL-3.0.txt\n"
    "and licenses\\GPL-3.0.txt, and the Apache-2.0 text is in licenses\\APACHE-2.0.txt.\n\n"
    "Library replaceability (LGPL-3.0 section 4(d)(1)):\n"
    "  Qt6 / PySide6 / shiboken6 shared libraries are distributed as separate DLLs under\n"
    "  _internal\\PySide6\\ and _internal\\shiboken6\\ and may be replaced with compatible\n"
    "  versions by the recipient.\n\n"
    "Corresponding upstream source code:\n"
    "  Qt for Python (PySide6 / shiboken6): https://download.qt.io/official_releases/QtForPython/\n"
    "  Qt6 libraries: https://download.qt.io/archive/qt/\n"
)


def _ensure_models_verified(
    recipe: BuildRecipe,
    models_dir: Path,
    *,
    fetch_models: bool,
    dry_run: bool,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Verify required and optional ONNX files against models/CHECKSUMS.sha256."""
    checksums_file = models_dir / "CHECKSUMS.sha256"
    expected = load_expected_checksums(checksums_file)
    verified: dict[str, str] = {}
    bundled_optional: list[str] = []

    if fetch_models and (recipe.required_weights or recipe.optional_weights) and not dry_run:
        from tools.fetch_models import DEFAULT_REPO, DEFAULT_TAG, fetch_model

        key_map = {
            "models/organs.onnx.data": "organs",
            "models/recon_dl_v20.onnx.data": "recon_dl",
        }
        repo = os.environ.get("MUI_MODEL_REPO", DEFAULT_REPO)
        tag = os.environ.get("MUI_MODEL_RELEASE_TAG", DEFAULT_TAG)
        root_dir = models_dir.parent if models_dir.name == "models" else REPO_ROOT

        for rel in recipe.required_weights:
            ok, status = fetch_model(
                key_map[rel],
                root=root_dir,
                repo=repo,
                tag=tag,
                checksums_path=checksums_file,
            )
            if not ok:
                raise RuntimeError(f"Failed to fetch required weight {rel}: {status}")

        for rel in recipe.optional_weights:
            ok, status = fetch_model(
                key_map[rel],
                root=root_dir,
                repo=repo,
                tag=tag,
                checksums_path=checksums_file,
            )
            if not ok:
                print(
                    f"[WARN] Optional weight {rel} unavailable ({status}); continuing with DL button disabled.",
                    file=sys.stderr,
                )

    for rel in recipe.required_models + recipe.required_weights:
        rel_path = Path(rel)
        target = models_dir / rel_path.name
        if rel not in expected:
            raise KeyError(f"Missing digest in {checksums_file}: {rel}")
        if not target.is_file():
            if dry_run and rel in recipe.required_weights:
                verified[rel] = f"MISSING_LOCAL (expected {expected[rel][:12]}...)"
                continue
            raise FileNotFoundError(
                f"Required model file missing for {recipe.edition_id}: {target}. "
                "Re-run with --fetch-models or place the verified file in models/."
            )
        actual = sha256_file(target)
        if actual != expected[rel]:
            raise ValueError(
                f"SHA-256 mismatch for {target}: expected {expected[rel]}, got {actual}"
            )
        verified[rel] = actual

    for rel in recipe.optional_weights:
        rel_path = Path(rel)
        target = models_dir / rel_path.name
        if rel not in expected:
            raise KeyError(f"Missing digest in {checksums_file}: {rel}")
        if not target.is_file():
            verified[rel] = f"OPTIONAL_MISSING (expected {expected[rel][:12]}...)"
            continue
        actual = sha256_file(target)
        if actual != expected[rel]:
            raise ValueError(
                f"SHA-256 mismatch for optional {target}: expected {expected[rel]}, got {actual}"
            )
        verified[rel] = actual
        bundled_optional.append(rel)

    return verified, tuple(bundled_optional)


def _stage_sources_with_cython(
    stage_dir: Path,
    cython_mode: str,
) -> Path:
    """Prepare isolated build directory, optionally compiling core modules to .pyd/.so."""
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True)

    for mod in DESKTOP_TOP_MODULES:
        src = REPO_ROOT / f"{mod}.py"
        if not src.is_file():
            raise FileNotFoundError(f"Missing whitelisted desktop module: {src}")
        shutil.copy2(src, stage_dir / f"{mod}.py")

    ui_dst = stage_dir / "workstation_ui"
    ui_dst.mkdir()
    shutil.copy2(REPO_ROOT / "workstation_ui" / "__init__.py", ui_dst / "__init__.py")
    for sub in DESKTOP_UI_SUBMODULES:
        src = REPO_ROOT / "workstation_ui" / f"{sub}.py"
        if not src.is_file():
            raise FileNotFoundError(f"Missing whitelisted UI module: {src}")
        shutil.copy2(src, ui_dst / f"{sub}.py")

    cy_top, cy_ui = compute_cython_targets(cython_mode)
    if not cy_top and not cy_ui:
        return stage_dir

    targets = [f"{mod}.py" for mod in cy_top] + [
        f"workstation_ui/{sub}.py" for sub in cy_ui
    ]
    compile_driver = (
        "from Cython.Build import cythonize\n"
        "from setuptools import Extension, setup\n"
        f"targets = {targets!r}\n"
        "exts = [Extension(t[:-3].replace('/', '.'), [t]) for t in targets]\n"
        "setup(ext_modules=cythonize(exts, compiler_directives={'language_level': '3'}))\n"
    )
    driver_path = stage_dir / "_build_pyd.py"
    driver_path.write_text(compile_driver, encoding="utf-8")

    subprocess.run(
        [sys.executable, str(driver_path), "build_ext", "--inplace"],
        cwd=stage_dir,
        check=True,
    )

    for rel in targets:
        py_file = stage_dir / rel
        c_file = py_file.with_suffix(".c")
        if py_file.exists():
            py_file.unlink()
        if c_file.exists():
            c_file.unlink()
    driver_path.unlink()
    build_tmp = stage_dir / "build"
    if build_tmp.exists():
        shutil.rmtree(build_tmp)
    return stage_dir


def _build_pyinstaller_command(
    recipe: BuildRecipe,
    stage_dir: Path,
    dist_tmp: Path,
    work_tmp: Path,
    spec_tmp: Path,
    models_dir: Path,
) -> list[str]:
    sep = ";" if os.name == "nt" else ":"
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        "MUI",
        "--paths",
        str(stage_dir),
        "--distpath",
        str(dist_tmp),
        "--workpath",
        str(work_tmp),
        "--specpath",
        str(spec_tmp),
        "--add-data",
        f"{REPO_ROOT / 'style.qss'}{sep}.",
        "--add-data",
        f"{models_dir / 'organ_labels_candidate.json'}{sep}models",
        "--add-data",
        f"{models_dir / 'CHECKSUMS.sha256'}{sep}models",
    ]
    for name in MODEL_CARD_FILES:
        src = REPO_ROOT / "experiments" / "results" / name
        if src.is_file():
            cmd.extend(["--add-data", f"{src}{sep}experiments/results"])

    for mod in DESKTOP_TOP_MODULES:
        if mod != "main":
            cmd.extend(["--hidden-import", mod])
    cmd.extend(["--hidden-import", "workstation_ui"])
    for sub in DESKTOP_UI_SUBMODULES:
        cmd.extend(["--hidden-import", f"workstation_ui.{sub}"])

    for pkg in (
        "PySide6.QtCore",
        "PySide6.QtGui",
        "PySide6.QtWidgets",
        "shiboken6",
        "pydicom",
        "numpy",
        "scipy",
        "scipy.ndimage",
        "scipy.interpolate",
        "scipy.spatial",
        "scipy.sparse",
        "scipy.sparse.csgraph",
        "scipy.optimize",
        "scipy.special",
        "scipy._lib.messagestream",
        "skimage",
        "skimage._shared",
        "skimage.transform",
        "skimage.draw",
        "skimage.measure",
    ):
        cmd.extend(["--hidden-import", pkg])

    cmd.extend(["--collect-submodules", "pydicom"])
    cmd.extend(["--collect-submodules", "scipy.ndimage"])
    cmd.extend(["--collect-submodules", "scipy.interpolate"])
    cmd.extend(["--collect-submodules", "scipy.spatial"])
    cmd.extend(["--collect-submodules", "scipy.sparse"])
    cmd.extend(["--collect-submodules", "scipy.sparse.csgraph"])
    cmd.extend(["--collect-submodules", "scipy.optimize"])
    cmd.extend(["--collect-data", "skimage"])
    cmd.extend(["--collect-submodules", "skimage.transform"])
    cmd.extend(["--collect-submodules", "skimage.draw"])
    cmd.extend(["--collect-submodules", "skimage.measure"])

    if recipe.include_onnxruntime:
        cmd.extend(["--collect-all", "onnxruntime"])
    if recipe.include_simpleitk:
        cmd.extend(["--collect-all", "SimpleITK"])

    for excl in recipe.excluded_modules:
        cmd.extend(["--exclude-module", excl])

    cmd.append(str(stage_dir / "main.py"))
    return cmd


def _populate_package_extras(
    pkg_dir: Path,
    recipe: BuildRecipe,
    models_dir: Path,
    *,
    bundled_optional: tuple[str, ...] = (),
) -> None:
    (pkg_dir / "edition.json").write_text(
        json.dumps({"edition": recipe.edition_id}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (pkg_dir / "portable.flag").write_text(
        "portable=1\n", encoding="utf-8"
    )
    (pkg_dir / "使用说明.txt").write_text(
        build_readme_text(recipe, bundled_optional=bundled_optional), encoding="utf-8"
    )

    shutil.copy2(REPO_ROOT / "LICENSE", pkg_dir / "LICENSE")
    shutil.copy2(REPO_ROOT / "THIRD_PARTY_NOTICES.md", pkg_dir / "THIRD_PARTY_NOTICES.md")
    lic_dir = pkg_dir / "licenses"
    lic_dir.mkdir(exist_ok=True)
    for lic_name in ("APACHE-2.0.txt", "LGPL-3.0.txt", "GPL-3.0.txt"):
        shutil.copy2(REPO_ROOT / "licenses" / lic_name, lic_dir / lic_name)
    (lic_dir / "LGPL-3.0-NOTICE.txt").write_bytes(_LGPL_NOTICE_TEXT.encode("utf-8"))

    all_models = recipe.required_models + recipe.required_weights + bundled_optional
    if all_models:
        dst_models = pkg_dir / "models"
        dst_models.mkdir(exist_ok=True)
        shutil.copy2(models_dir / "organ_labels_candidate.json", dst_models / "organ_labels_candidate.json")
        shutil.copy2(models_dir / "CHECKSUMS.sha256", dst_models / "CHECKSUMS.sha256")
        for rel in all_models:
            name = Path(rel).name
            shutil.copy2(models_dir / name, dst_models / name)

    if recipe.include_demo_dicom:
        demo_dir = pkg_dir / "demo_dicom"
        subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "generate_demo_dicom.py"), "--output", str(demo_dir)],
            check=True,
        )


def _is_allowed_bundled_experiments_path(rel: Path, *, is_dir: bool) -> bool:
    """Allow only the 8 model-card result summaries under _internal/experiments/results/."""
    if is_dir:
        return rel.parts in {("_internal", "experiments"), ("_internal", "experiments", "results")}
    return (
        len(rel.parts) == 4
        and rel.parts[:3] == ("_internal", "experiments", "results")
        and rel.parts[3] in MODEL_CARD_FILES
    )


def _is_allowed_dicom_path(rel: Path) -> bool:
    """Allow only synthetic demo_dicom/ files and pydicom's own charset/palette fixtures."""
    if rel.parts and rel.parts[0] == "demo_dicom":
        return True
    return (
        len(rel.parts) >= 4
        and rel.parts[:3] == ("_internal", "pydicom", "data")
        and rel.parts[3] in {"charset_files", "palettes"}
    )


def audit_package_directory(pkg_dir: Path, recipe: BuildRecipe) -> list[str]:
    """Audit built directory for forbidden research/patient artifacts and required files."""
    errors: list[str] = []
    if not (pkg_dir / "edition.json").is_file():
        errors.append("missing edition.json")
    if not (pkg_dir / "portable.flag").is_file():
        errors.append("missing portable.flag")
    if not (pkg_dir / "LICENSE").is_file():
        errors.append("missing LICENSE")
    for lic_rel in (
        "licenses/APACHE-2.0.txt",
        "licenses/LGPL-3.0.txt",
        "licenses/GPL-3.0.txt",
        "licenses/LGPL-3.0-NOTICE.txt",
    ):
        if not (pkg_dir / lic_rel).is_file():
            errors.append(f"missing {lic_rel}")
    if (pkg_dir / "licenses" / "LicenseRef-Qt-Commercial.txt").exists():
        errors.append("unexpected commercial Qt license file: licenses/LicenseRef-Qt-Commercial.txt")

    for rel in recipe.required_models + recipe.required_weights:
        target = pkg_dir / rel
        if not target.is_file():
            errors.append(f"missing required model file: {rel}")

    for path in pkg_dir.rglob("*"):
        rel = path.relative_to(pkg_dir)
        parts = set(rel.parts)
        bad_dirs = parts & FORBIDDEN_DIR_NAMES
        if bad_dirs:
            if bad_dirs == {"experiments"} and _is_allowed_bundled_experiments_path(
                rel, is_dir=path.is_dir()
            ):
                continue
            errors.append(f"forbidden directory in bundle: {rel}")
            continue
        name = path.name
        if name.startswith(("p5_", "vs_seg_t1_supervisor", "vs_seg_t1_p4_audit", "vs_seg_t1_research_adapter")):
            errors.append(f"forbidden research script in bundle: {rel}")
        if path.suffix.lower() == ".dcm" and not _is_allowed_dicom_path(rel):
            errors.append(f"unexpected non-demo DICOM file in bundle: {rel}")
        if path.suffix.lower() in {".nii", ".gz", ".pt"} and path.name.endswith((".nii", ".nii.gz", ".pt")):
            errors.append(f"unexpected external dataset/checkpoint in bundle: {rel}")
    return errors


def _zip_directory(pkg_dir: Path, zip_path: Path) -> str:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(pkg_dir.rglob("*")):
            if file_path.is_file():
                arcname = Path(pkg_dir.name) / file_path.relative_to(pkg_dir)
                zf.write(file_path, arcname=arcname.as_posix())
    digest = hashlib.sha256()
    with zip_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_edition(
    edition_id: str,
    *,
    output_dir: Path,
    models_dir: Path,
    cython_mode: str = "core",
    fetch_models: bool = False,
    dry_run: bool = False,
) -> dict:
    """Build or dry-run validate one Windows portable edition package."""
    recipe = BUILD_RECIPES[edition_id]
    model_status, bundled_optional = _ensure_models_verified(
        recipe, models_dir, fetch_models=fetch_models, dry_run=dry_run
    )
    cy_top, cy_ui = compute_cython_targets(cython_mode)
    output_dir.mkdir(parents=True, exist_ok=True)
    plan = {
        "edition_id": recipe.edition_id,
        "package_name": recipe.package_name,
        "cython_mode": cython_mode,
        "cython_top_modules": list(cy_top),
        "cython_ui_submodules": list(cy_ui),
        "desktop_top_modules": list(DESKTOP_TOP_MODULES),
        "desktop_ui_submodules": list(DESKTOP_UI_SUBMODULES),
        "excluded_modules": list(recipe.excluded_modules),
        "include_onnxruntime": recipe.include_onnxruntime,
        "include_simpleitk": recipe.include_simpleitk,
        "include_demo_dicom": recipe.include_demo_dicom,
        "model_verification": model_status,
        "bundled_optional_weights": list(bundled_optional),
        "dry_run": dry_run,
    }
    if dry_run:
        plan_path = output_dir / f"{recipe.package_name}.build_plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return plan

    if os.name != "nt":
        raise RuntimeError(
            "Windows executable builds must run on Windows (pass --dry-run on macOS/Linux)."
        )

    work_root = output_dir / f"_work_{recipe.edition_id}"
    if work_root.exists():
        shutil.rmtree(work_root)
    work_root.mkdir(parents=True)

    stage_dir = _stage_sources_with_cython(work_root / "py_stage", cython_mode)
    dist_tmp = work_root / "dist_tmp"
    pyi_work = work_root / "pyi_work"
    spec_tmp = work_root / "spec_tmp"
    cmd = _build_pyinstaller_command(recipe, stage_dir, dist_tmp, pyi_work, spec_tmp, models_dir)
    subprocess.run(cmd, cwd=stage_dir, check=True)

    built_dir = dist_tmp / "MUI"
    pkg_dir = output_dir / recipe.package_name
    if pkg_dir.exists():
        shutil.rmtree(pkg_dir)
    shutil.move(str(built_dir), str(pkg_dir))
    _populate_package_extras(pkg_dir, recipe, models_dir, bundled_optional=bundled_optional)

    audit_errors = audit_package_directory(pkg_dir, recipe)
    if audit_errors:
        raise RuntimeError(f"Package audit failed for {recipe.edition_id}: {audit_errors}")

    zip_path = output_dir / f"{recipe.package_name}.zip"
    if zip_path.exists():
        zip_path.unlink()
    zip_sha = _zip_directory(pkg_dir, zip_path)
    plan["zip_path"] = str(zip_path)
    plan["zip_sha256"] = zip_sha
    shutil.rmtree(work_root)
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build portable Windows editions for MUI")
    parser.add_argument(
        "--edition",
        choices=("pro-offline", "clinical-lite", "recon-lab", "all"),
        default="all",
        help="Target edition to build (default: all)",
    )
    parser.add_argument(
        "--cython-mode",
        choices=("core", "all", "none"),
        default="core",
        help="Which whitelisted modules to compile to .pyd via Cython (default: core)",
    )
    parser.add_argument(
        "--output-dir",
        default=str(REPO_ROOT / "dist" / "windows"),
        help="Output directory for built packages and ZIP archives",
    )
    parser.add_argument(
        "--models-dir",
        default=str(REPO_ROOT / "models"),
        help="Directory containing models/*.onnx and optional *.onnx.data",
    )
    parser.add_argument(
        "--fetch-models",
        action="store_true",
        help="Fetch and verify missing external ONNX weights from GitHub Releases",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate manifests, exclusions, and checksums without building binaries",
    )
    args = parser.parse_args(argv)

    targets = list(BUILD_RECIPES) if args.edition == "all" else [args.edition]
    out_dir = Path(args.output_dir).resolve()
    models_dir = Path(args.models_dir).resolve()
    results = []
    for ed in targets:
        res = build_edition(
            ed,
            output_dir=out_dir,
            models_dir=models_dir,
            cython_mode=args.cython_mode,
            fetch_models=args.fetch_models,
            dry_run=args.dry_run,
        )
        results.append(res)
        print(f"[OK] {ed}: {res['package_name']} (dry_run={args.dry_run})")

    if not args.dry_run:
        sums = [f"{r['zip_sha256']}  {Path(r['zip_path']).name}" for r in results]
        (out_dir / "SHA256SUMS.txt").write_bytes(("\n".join(sums) + "\n").encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
