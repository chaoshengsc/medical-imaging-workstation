"""Generate a synthetic, zero-PHI CT DICOM phantom series for teaching/demo use."""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid

DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent.parent / "demo_dicom"
_RESCALE_INTERCEPT = -1024.0


def build_demo_volume(
    slices: int = 32,
    size: int = 128,
    spacing_xy: float = 1.5,
    slice_thickness: float = 2.0,
) -> np.ndarray:
    """Build a 3D synthetic CT phantom volume in Hounsfield Units (int16, ZxHxW).

    Includes air background (-1000 HU), body soft tissue (+40 HU), subcutaneous
    fat (-90 HU), left/right lung cavities (-750 HU), spine (+450 HU), liver
    (+65 HU), left/right kidneys (+45 HU), and a contrast lesion (+130 HU).
    """
    if slices < 4 or size < 32:
        raise ValueError("slices must be >= 4 and size must be >= 32")

    _ = (spacing_xy, slice_thickness)
    vol = np.full((slices, size, size), -1000, dtype=np.int16)

    yy, xx = np.ogrid[:size, :size]
    cy, cx = size / 2.0, size / 2.0
    ry_outer, rx_outer = size * 0.34, size * 0.41
    body_norm = ((yy - cy) / ry_outer) ** 2 + ((xx - cx) / rx_outer) ** 2
    body_mask = body_norm <= 1.0

    # Inner boundary leaves a 4-7 px subcutaneous fat rim inside the body contour.
    rim_scale = max(0.78, 1.0 - max(4.0, size * 0.045) / ry_outer)
    inner_body = ((yy - cy) / (ry_outer * rim_scale)) ** 2 + ((xx - cx) / (rx_outer * rim_scale)) ** 2 <= 1.0
    subcut_fat = body_mask & ~inner_body

    # Posterior spine along the full Z span (anterior is -Y, posterior is +Y in LPS).
    spine_cy = cy + ry_outer * 0.42
    spine_r = max(3.0, size * 0.055)
    spine_mask = ((yy - spine_cy) ** 2 + (xx - cx) ** 2) <= spine_r ** 2

    # Paired lung cavities in the superior half (smaller z indices).
    lung_z_end = max(2, int(round(slices * 0.56)))
    lung_cy = cy - ry_outer * 0.08
    lung_ry = ry_outer * 0.46
    lung_rx = rx_outer * 0.27
    right_lung_cx = cx - rx_outer * 0.38  # patient R sits on image left (-X in LPS)
    left_lung_cx = cx + rx_outer * 0.38   # patient L sits on image right (+X in LPS)
    lung_r_2d = ((yy - lung_cy) / lung_ry) ** 2 + ((xx - right_lung_cx) / lung_rx) ** 2 <= 1.0
    lung_l_2d = ((yy - lung_cy) / lung_ry) ** 2 + ((xx - left_lung_cx) / lung_rx) ** 2 <= 1.0

    # Liver in mid-to-inferior right abdomen (-X).
    liver_z_start = max(1, int(round(slices * 0.42)))
    liver_z_end = min(slices - 1, int(round(slices * 0.85)))
    liver_2d = ((yy - (cy - ry_outer * 0.05)) / (ry_outer * 0.38)) ** 2 + (
        (xx - (cx - rx_outer * 0.34)) / (rx_outer * 0.33)
    ) ** 2 <= 1.0

    # Paired kidneys in the inferior half, flanking the spine.
    kidney_z_start = max(2, int(round(slices * 0.50)))
    kidney_z_end = min(slices - 1, int(round(slices * 0.90)))
    k_cy = cy + ry_outer * 0.28
    k_ry = ry_outer * 0.19
    k_rx = rx_outer * 0.14
    rkidney_2d = ((yy - k_cy) / k_ry) ** 2 + ((xx - (cx - rx_outer * 0.29)) / k_rx) ** 2 <= 1.0
    lkidney_2d = ((yy - k_cy) / k_ry) ** 2 + ((xx - (cx + rx_outer * 0.29)) / k_rx) ** 2 <= 1.0

    # Spherical hyperdense focal lesion inside the synthetic liver for ROI/3D mesh demos.
    lesion_cz = slices * 0.62
    lesion_cy = cy - ry_outer * 0.06
    lesion_cx = cx - rx_outer * 0.32
    lesion_r = max(2.5, min(slices * 0.12, size * 0.045))
    zz = np.arange(slices, dtype=np.float32)[:, None, None]
    lesion_3d = (
        ((zz - lesion_cz) ** 2 + (yy[None, :, :] - lesion_cy) ** 2 + (xx[None, :, :] - lesion_cx) ** 2)
        <= lesion_r ** 2
    )

    for z in range(slices):
        sl = vol[z]
        sl[body_mask] = 40
        sl[subcut_fat] = -90
        if z < lung_z_end:
            sl[lung_r_2d | lung_l_2d] = -750
        if liver_z_start <= z < liver_z_end:
            sl[liver_2d] = 65
        if kidney_z_start <= z < kidney_z_end:
            sl[rkidney_2d | lkidney_2d] = 45
        sl[spine_mask] = 450
    vol[lesion_3d] = 130
    return vol


def generate_demo_dicom(
    output_dir: str | os.PathLike[str],
    *,
    slices: int = 32,
    size: int = 128,
    spacing_xy: float = 1.5,
    slice_thickness: float = 2.0,
    overwrite: bool = False,
) -> Path:
    """Write a canonical single-frame CT DICOM series to ``output_dir``."""
    out_path = Path(output_dir).expanduser().resolve()
    if out_path.exists():
        existing = list(out_path.iterdir())
        if existing:
            if not overwrite:
                raise FileExistsError(
                    f"Output directory is not empty: {out_path}. Pass --force / overwrite=True to replace."
                )
            for item in existing:
                if item.is_file() and item.suffix.lower() == ".dcm":
                    item.unlink()
    out_path.mkdir(parents=True, exist_ok=True)

    volume = build_demo_volume(
        slices=slices,
        size=size,
        spacing_xy=spacing_xy,
        slice_thickness=slice_thickness,
    )

    study_uid = generate_uid()
    series_uid = generate_uid()
    frame_uid = generate_uid()
    now = datetime.now(timezone.utc)
    study_date = now.strftime("%Y%m%d")
    study_time = now.strftime("%H%M%S")
    origin_xy = -(size * spacing_xy) / 2.0

    for idx in range(slices):
        sop_uid = generate_uid()
        file_path = out_path / f"slice_{idx + 1:04d}.dcm"

        meta = FileMetaDataset()
        meta.MediaStorageSOPClassUID = CTImageStorage
        meta.MediaStorageSOPInstanceUID = sop_uid
        meta.TransferSyntaxUID = ExplicitVRLittleEndian

        ds = FileDataset(str(file_path), {}, file_meta=meta, preamble=b"\0" * 128)
        ds.is_little_endian = True
        ds.is_implicit_VR = False

        ds.PatientName = "SYNTHETIC^PHANTOM"
        ds.PatientID = "SYNTH-DEMO-001"
        ds.IssuerOfPatientID = "MUI-SYNTHETIC"
        ds.PatientIdentityRemoved = "YES"
        ds.StudyDate = study_date
        ds.StudyTime = study_time
        ds.StudyDescription = "Synthetic Teaching CT Phantom (Non-Clinical)"
        ds.SeriesDescription = f"Synthetic CT Phantom {spacing_xy:.1f}x{spacing_xy:.1f}x{slice_thickness:.1f}mm"

        ds.StudyInstanceUID = study_uid
        ds.SeriesInstanceUID = series_uid
        ds.FrameOfReferenceUID = frame_uid
        ds.SOPInstanceUID = sop_uid
        ds.SOPClassUID = CTImageStorage

        ds.Modality = "CT"
        ds.ImageType = ["ORIGINAL", "PRIMARY", "AXIAL"]
        ds.RescaleType = "HU"
        ds.RescaleSlope = 1.0
        ds.RescaleIntercept = _RESCALE_INTERCEPT
        ds.WindowCenter = 40.0
        ds.WindowWidth = 400.0

        z_mm = float(idx * slice_thickness)
        ds.InstanceNumber = idx + 1
        ds.SliceLocation = z_mm
        ds.ImagePositionPatient = [origin_xy, origin_xy, z_mm]
        ds.ImageOrientationPatient = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]
        ds.PixelSpacing = [float(spacing_xy), float(spacing_xy)]
        ds.SliceThickness = float(slice_thickness)
        ds.SpacingBetweenSlices = float(slice_thickness)

        ds.SamplesPerPixel = 1
        ds.PhotometricInterpretation = "MONOCHROME2"
        ds.Rows = size
        ds.Columns = size
        ds.BitsAllocated = 16
        ds.BitsStored = 16
        ds.HighBit = 15
        ds.PixelRepresentation = 0

        stored = np.clip(np.round(volume[idx].astype(np.float32) - _RESCALE_INTERCEPT), 0, 65535).astype(np.uint16)
        ds.PixelData = stored.tobytes()
        ds.save_as(str(file_path), enforce_file_format=True)

    return out_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate a synthetic zero-PHI CT DICOM phantom series for MUI demo/testing."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Output directory for .dcm files (default: {DEFAULT_OUTPUT_DIR}).",
    )
    parser.add_argument("--slices", type=int, default=32, help="Number of axial slices (default: 32).")
    parser.add_argument("--size", type=int, default=128, help="In-plane matrix size (default: 128).")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Replace existing .dcm files if output directory is non-empty.",
    )
    args = parser.parse_args(argv)

    out_path = generate_demo_dicom(
        args.output,
        slices=args.slices,
        size=args.size,
        overwrite=args.force,
    )
    print(f"Generated {args.slices} synthetic CT DICOM slices in: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
