"""Edition definitions and runtime capability resolution."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass

import app_paths


@dataclass(frozen=True)
class EditionSpec:
    """Feature gates and window titles for a distribution edition."""

    edition_id: str
    title_zh: str
    title_en: str
    enable_clinical_tab: bool
    enable_recon_tab: bool
    enable_ai_organ: bool
    enable_recon_dl: bool
    enable_3d_registration: bool
    include_demo_dicom: bool


EDITIONS: dict[str, EditionSpec] = {
    "full": EditionSpec(
        edition_id="full",
        title_zh="医学影像工作站 Pro · 重建",
        title_en="Medical Imaging Workstation Pro + Reconstruction",
        enable_clinical_tab=True,
        enable_recon_tab=True,
        enable_ai_organ=True,
        enable_recon_dl=True,
        enable_3d_registration=True,
        include_demo_dicom=False,
    ),
    "pro-offline": EditionSpec(
        edition_id="pro-offline",
        title_zh="医学影像工作站 Pro（全功能离线演示版）",
        title_en="Medical Imaging Workstation Pro (Offline Edition)",
        enable_clinical_tab=True,
        enable_recon_tab=True,
        enable_ai_organ=True,
        enable_recon_dl=True,
        enable_3d_registration=True,
        include_demo_dicom=True,
    ),
    "clinical-lite": EditionSpec(
        edition_id="clinical-lite",
        title_zh="医学影像工作站 · 临床轻量阅片标注版",
        title_en="Medical Imaging Workstation · Clinical Lite",
        enable_clinical_tab=True,
        enable_recon_tab=False,
        enable_ai_organ=False,
        enable_recon_dl=False,
        enable_3d_registration=False,
        include_demo_dicom=True,
    ),
    "recon-lab": EditionSpec(
        edition_id="recon-lab",
        title_zh="医学影像工作站 · CT 重建教学实验版",
        title_en="Medical Imaging Workstation · Recon Lab",
        enable_clinical_tab=False,
        enable_recon_tab=True,
        enable_ai_organ=False,
        enable_recon_dl=True,
        enable_3d_registration=False,
        include_demo_dicom=False,
    ),
}


def _normalize_edition_id(value: str) -> EditionSpec:
    key = value.strip().lower()
    if key not in EDITIONS:
        valid = ", ".join(sorted(EDITIONS))
        raise ValueError(f"Unknown edition {value!r}; expected one of: {valid}")
    return EDITIONS[key]


def resolve_edition(explicit: str | None = None) -> EditionSpec:
    """Resolve active EditionSpec from explicit arg, env var, edition.json, or default."""
    if explicit is not None and explicit.strip():
        return _normalize_edition_id(explicit)

    env_val = os.environ.get("MUI_EDITION", "").strip()
    if env_val:
        return _normalize_edition_id(env_val)

    seen = set()
    for root in (app_paths.exe_dir(), app_paths.bundle_root()):
        cfg_path = root / "edition.json"
        if cfg_path in seen:
            continue
        seen.add(cfg_path)
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValueError(f"Invalid edition config in {cfg_path}: {exc}") from exc
            if isinstance(data, dict) and isinstance(data.get("edition"), str):
                return _normalize_edition_id(data["edition"])

    return EDITIONS["full"]
