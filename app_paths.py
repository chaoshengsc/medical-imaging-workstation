"""Cross-platform path resolution for source and frozen portable builds."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_APP_DIR_NAME = "MedicalImagingWorkstation"


def is_frozen() -> bool:
    """Return True when running from a PyInstaller/frozen executable."""
    return bool(getattr(sys, "frozen", False))


def bundle_root() -> Path:
    """Return the read-only bundle directory (_MEIPASS when frozen, repo root otherwise)."""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def exe_dir() -> Path:
    """Return the executable directory when frozen, or repo root when running from source."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def is_portable_mode() -> bool:
    """Return True when portable mode is requested via env var or portable.flag."""
    env_flag = os.environ.get("MUI_PORTABLE", "").strip().lower()
    if env_flag in {"1", "true", "yes"}:
        return True
    if env_flag in {"0", "false", "no"}:
        return False
    return (exe_dir() / "portable.flag").is_file()


def _os_local_data_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / _APP_DIR_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / _APP_DIR_NAME
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / _APP_DIR_NAME


def _dir_writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        fd, probe_name = tempfile.mkstemp(prefix=".mui_write_probe_", dir=str(path))
        os.close(fd)
        os.unlink(probe_name)
        return True
    except OSError:
        return False


def user_data_root() -> Path:
    """Return the writable root for user projects, exports, caches, and settings."""
    if not is_frozen() and not is_portable_mode():
        return bundle_root()
    if is_portable_mode():
        portable_dir = exe_dir() / "user_data"
        if _dir_writable(portable_dir):
            return portable_dir
    return _os_local_data_dir()


def resource_path(*parts: str) -> str:
    """Resolve a read-only resource path inside bundle_root (or exe_dir when frozen)."""
    candidate = bundle_root().joinpath(*parts)
    if candidate.exists() or not is_frozen():
        return str(candidate)
    alt = exe_dir().joinpath(*parts)
    if alt.exists():
        return str(alt)
    return str(candidate)


def model_path(filename: str) -> str:
    """Resolve an ONNX model or sidecar path across exe, bundle, and user data dirs."""
    candidates = [
        exe_dir() / "models" / filename,
        bundle_root() / "models" / filename,
        user_data_root() / "models" / filename,
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return str(bundle_root() / "models" / filename)


def demo_dicom_dir() -> str | None:
    """Return bundled synthetic demo DICOM directory when present and non-empty."""
    candidates = [exe_dir() / "demo_dicom"]
    if bundle_root() != exe_dir():
        candidates.append(bundle_root() / "demo_dicom")
    for candidate in candidates:
        if candidate.is_dir():
            try:
                if any(
                    entry.is_file() and entry.name.lower().endswith(".dcm")
                    for entry in candidate.iterdir()
                ):
                    return str(candidate)
            except OSError:
                continue
    return None


def default_projects_dir() -> str:
    """Return the default directory for saved .miwproj files."""
    return str(user_data_root() / "Annotation_Projects")


def default_exports_dir() -> str:
    """Return the default directory for exported masks, meshes, and CSVs."""
    return str(user_data_root() / "Exported_Lesions")


def default_matrix_cache_dir() -> str:
    """Return the writable directory for reconstruction system-matrix cache files."""
    return str(user_data_root() / ".matrix_cache")


def default_settings_ini() -> str | None:
    """Return explicit INI path for QSettings when overridden, frozen, or portable."""
    override = os.environ.get("MUI_PROJECT_SETTINGS_INI", "").strip()
    if override:
        return os.path.abspath(override)
    if is_portable_mode() or is_frozen():
        return str(user_data_root() / "settings.ini")
    return None


def model_card_results_dir() -> str:
    """Return the read-only directory containing model card evaluation summaries."""
    return resource_path("experiments", "results")
