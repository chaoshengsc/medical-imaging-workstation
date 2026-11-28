"""C3 subject pairing independent of the fitting set; preflight does not invoke a segmenter."""

import csv
import hashlib
import importlib.util
import json
import os
import re
import sys
from dataclasses import replace
from pathlib import Path

import nibabel as nib
import numpy as np
import pydicom
from scipy import ndimage

from study_data import SeriesVolume

root = Path(os.environ.get("MUI_C3_REFERENCE_CACHE", Path(__file__).resolve().parent))


def load(path):
    spec = importlib.util.spec_from_file_location("frozen_seg" + path.stem, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def cases():
    orig = root.parent / "fat_c3"
    prev = [
        pydicom.dcmread(str(p / "image.dcm"), stop_before_pixels=True)
        for p in sorted(orig.glob("case??"))
    ]
    pts = {str(x.PatientID).strip() for x in prev}
    studies = {str(x.StudyInstanceUID) for x in prev}
    sops = {str(x.SOPInstanceUID) for x in prev}
    assert "" not in pts and len(pts) == len(studies) == len(sops) == 5
    selected = json.loads((root / "fat_c3/selection.json").read_text())["selected"]
    selected += json.loads((root / "fat_c3/replacement_selection.json").read_text())["selected"]
    for member in selected:
        path = root / "fat_c3" / f"case{member['case']:02d}" / member["role"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == member["sha256"]
    for p in sorted((root / "fat_c3").glob("case??")):
        ds = pydicom.dcmread(str(p / "image.dcm"))
        assert (
            str(ds.PatientID).strip()
            and str(ds.PatientID) not in pts
            and str(ds.StudyInstanceUID) not in studies
            and str(ds.SOPInstanceUID) not in sops
        )
        pts.add(str(ds.PatientID))
        studies.add(str(ds.StudyInstanceUID))
        sops.add(str(ds.SOPInstanceUID))
        src = SeriesVolume.from_datasets([ds])
        assert (
            src.intensity_unit == "HU"
            and src.geometry.hu_calibrated
            and src.source_binding is not None
        )
        raw = ds.pixel_array.astype(np.float64)
        hu = raw * float(ds.RescaleSlope) + float(ds.RescaleIntercept)
        np.testing.assert_array_equal(hu, src.volume[0])
        n = nib.load(p / "ref.nii.gz")
        m = np.asanyarray(n.dataobj)
        zs = np.flatnonzero(np.any(m, axis=(0, 1)))
        assert len(zs) == 1
        ref = m[:, :, zs[0]].T == 5
        tag = np.frombuffer((p / "ref.tag").read_bytes()[-raw.size :], np.uint8).reshape(raw.shape)
        assert (
            set(np.unique(tag)) <= {0, 1, 5}
            and ref.shape == raw.shape
            and np.array_equal(ref, tag == 5)
            and ref.any()
        )
        mat = np.eye(4)
        d = np.asarray(ds.ImageOrientationPatient).astype(float)
        sp = np.asarray(ds.PixelSpacing).astype(float)
        mat[:3, 0] = sp[1] * d[:3]
        mat[:3, 1] = sp[0] * d[3:]
        mat[:3, 3] = np.asarray(ds.ImagePositionPatient).astype(float)
        frame = np.diag([-1, -1, 1, 1]) @ n.affine
        mat[:3, 2] = frame[:3, 2]
        points = [
            (0, 0),
            (0, raw.shape[0] - 1),
            (raw.shape[1] - 1, 0),
            (raw.shape[1] - 1, raw.shape[0] - 1),
            ((raw.shape[1] - 1) / 2, (raw.shape[0] - 1) / 2),
        ]
        err = max(
            float(np.linalg.norm((mat @ [x, y, 0, 1]) - (frame @ [x, y, int(zs[0]), 1])))
            for x, y in points
        )
        header = (p / "ref.tag").read_bytes()[: -raw.size].split(b"\x0c")[0].decode("ascii")
        fields = dict(re.findall(r"(\w+):([^\s]+)", header))
        assert (int(fields["y"]), int(fields["x"]), int(fields["z"]), fields["type"]) == (
            *raw.shape,
            1,
            "BYTE",
        )
        tag_mat = np.eye(4)
        tag_mat[:3, 3] = [float(fields["org_" + a]) for a in "xyz"]
        for i, (orientation, interval) in enumerate([("h", "x"), ("v", "y")]):
            tag_mat[:3, i] = np.array(
                [float(fields[f"dir_{orientation}_{a}"]) for a in "xyz"]
            ) * float(fields["inc_" + interval])
        tag_err = max(
            float(np.linalg.norm((mat @ [x, y, 0, 1]) - (tag_mat @ [x, y, 0, 1])))
            for x, y in points
        )
        # The source TAG rounds origin, increments and unit vectors to four decimals.
        assert (
            tag_err < 0.06 and abs(float(fields["epais"]) - float(ds.SliceThickness)) <= 0.000051
        ), (p, tag_err)
        # Score only one DICOM plane. Through-plane column has no role in its area.
        mat[:3, 2] = np.cross(d[:3], d[3:]) * float(ds.SliceThickness)
        yield p, replace(src, affine=mat), tag == 5, tag, sp, err, tag_err


def metrics(gt, pred, sp, hu, tag):
    p = pred != 0
    tp = int(np.sum(gt & p))
    fp = int(np.sum(p & ~gt))
    fn = int(np.sum((~p) & gt))
    area = float(np.prod(sp) / 100)
    lab, _ = ndimage.label(hu > -500)
    sizes = np.bincount(lab.ravel())
    body = ndimage.binary_fill_holes(lab == np.argmax(sizes[1:]) + 1)
    outside = ndimage.distance_transform_edt(~body, sampling=sp)
    ext_hu = (outside > 3) & (hu > 300)
    pads = ndimage.distance_transform_edt(~ext_hu, sampling=sp) <= 2
    extra = p & ~gt
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "dice": 2 * tp / (2 * tp + fp + fn),
        "recall": tp / (tp + fn),
        "reference_cm2": (tp + fn) * area,
        "predicted_cm2": (tp + fp) * area,
        "area_error_cm2": (fp - fn) * area,
        "fp_outside_3mm": int((extra & (outside > 3)).sum()),
        "fp_outside_near_support": int((extra & (outside > 3) & pads).sum()),
        "fp_on_reference_muscle": int((extra & (tag == 1)).sum()),
    }


if __name__ == "__main__":
    if len(sys.argv) == 1:
        rows = [
            {
                "case": p.name,
                "tag_corner_error_mm": tag_err,
                "nifti_corner_error_mm": err,
                "nifti_geometry_matches": err < 0.001,
                "validated": True,
            }
            for p, src, ref, tag, sp, err, tag_err in cases()
        ]
        assert {r["case"] for r in rows if r["nifti_geometry_matches"]} == {
            "case06",
            "case07",
            "case08",
            "case09",
            "case11",
        } and len(rows) == 6
        (root / "c3_preflight.json").write_text(json.dumps(rows, indent=2))
        print(
            "verified DICOM source and paired TAG on 6 unique subjects, five fully concordant NIfTI"
        )
    else:
        alg = load(Path(sys.argv[1]))
        out = []
        for p, src, gt, tag, sp, err, tag_err in cases():
            out.append(
                dict(
                    case=p.name,
                    nifti_geometry_matches=err < 0.001,
                    tag_corner_error_mm=tag_err,
                    nifti_corner_error_mm=err,
                    **metrics(gt, alg.fat_mask(src)[0], sp, src.volume[0], tag),
                )
            )
        with Path(sys.argv[2]).open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(out[0]))
            w.writeheader()
            w.writerows(out)
