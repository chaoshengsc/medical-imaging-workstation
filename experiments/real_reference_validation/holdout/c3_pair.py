"""C3 subject pairing independent of the fitting set; preflight does not invoke a segmenter."""

import re
from dataclasses import replace

import nibabel as nib
import numpy as np
import pydicom

from study_data import SeriesVolume


def inspect_pair(p):
    ds = pydicom.dcmread(str(p / "image.dcm"))
    src = SeriesVolume.from_datasets([ds])
    assert (
        src.intensity_unit == "HU" and src.geometry.hu_calibrated and src.source_binding is not None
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
        tag_mat[:3, i] = np.array([float(fields[f"dir_{orientation}_{a}"]) for a in "xyz"]) * float(
            fields["inc_" + interval]
        )
    tag_err = max(
        float(np.linalg.norm((mat @ [x, y, 0, 1]) - (tag_mat @ [x, y, 0, 1]))) for x, y in points
    )
    # The source TAG rounds origin, increments and unit vectors to four decimals.
    assert tag_err < 0.06 and abs(float(fields["epais"]) - float(ds.SliceThickness)) <= 0.000051, (
        p,
        tag_err,
    )
    # Score only one DICOM plane. Through-plane column has no role in its area.
    mat[:3, 2] = np.cross(d[:3], d[3:]) * float(ds.SliceThickness)
    return p, replace(src, affine=mat), tag == 5, tag, sp, err, tag_err
