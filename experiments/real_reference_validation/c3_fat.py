"""Evaluate the published C3 DICOM/annotation pairs on the one annotated axial plane."""

import argparse
import csv
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pydicom
import SimpleITK as sitk
from scipy import ndimage

from study_data import SeriesVolume
from workstation_ui.object_masks import _valid_hu_samples, fat_mask


def evaluate(case_dir, *, region_metrics=None):
    ds = pydicom.dcmread(case_dir / "image.dcm")
    source = SeriesVolume.from_datasets([ds])
    assert source.intensity_unit == "HU" and source.geometry.hu_calibrated and source.source_binding
    label_file = sitk.ReadImage(str(case_dir / "ref.nii.gz"))
    labels = sitk.GetArrayViewFromImage(label_file)
    annotated = np.flatnonzero(np.any(labels, axis=(1, 2)))
    assert len(annotated) == 1
    z = int(annotated[0])
    assert set(np.unique(labels[z])) == {0, 5}
    reference = labels[z] == 5
    height, width = reference.shape
    assert source.volume.shape == (1, height, width)
    tag = np.frombuffer((case_dir / "ref.tag").read_bytes()[-height * width :], np.uint8)
    tag = tag.reshape(reference.shape)
    assert set(np.unique(tag)) == {0, 1, 5}
    np.testing.assert_array_equal(reference, tag == 5)

    # Multiple axial DICOM slices are required to establish a native 3-D grid in the
    # viewer. Test only the published plane. Use the paired image's normal/pitch for
    # the third affine column, never duplicate slices or derive single-slice volumes.
    orientation = np.array(ds.ImageOrientationPatient, float).reshape(2, 3)
    sy, sx = map(float, ds.PixelSpacing)
    affine = np.eye(4)
    affine[:3, 0], affine[:3, 1] = orientation[0] * sx, orientation[1] * sy
    affine[:3, 2] = (
        np.array(label_file.GetDirection()).reshape(3, 3)[:, 2] * label_file.GetSpacing()[2]
    )
    affine[:3, 3] = np.array(ds.ImagePositionPatient, float)
    corners = (
        (0, 0),
        (width - 1, 0),
        (0, height - 1),
        (width - 1, height - 1),
        ((width - 1) / 2, (height - 1) / 2),
    )
    errors = []
    for x, y in corners:
        point = label_file.TransformContinuousIndexToPhysicalPoint((float(x), float(y), float(z)))
        errors.append(np.linalg.norm((affine @ (x, y, 0, 1))[:3] - point))
    assert max(errors) < 0.001
    np.testing.assert_allclose(orientation.ravel(), (1, 0, 0, 0, 1, 0), atol=1e-5)
    prediction = fat_mask(replace(source, affine=affine))[0].astype(bool)
    hu = source.volume[0]
    valid = _valid_hu_samples(hu, ds)
    threshold = (hu >= -190) & (hu <= -30)
    baseline = threshold & valid
    assert not np.any(prediction & ~baseline)
    hits = int((prediction & reference).sum())
    extra = prediction & ~reference
    missed = ~prediction & reference
    distance = ndimage.distance_transform_edt(~reference, sampling=(sy, sx))
    nr, npred = int(reference.sum()), int(prediction.sum())
    missing_in_range = int((missed & baseline).sum())
    extra_count = int(extra.sum())
    area = sy * sx / 100
    row = dict(
        case=case_dir.name,
        reference_px=nr,
        candidate_px=npred,
        tp=hits,
        fp=extra_count,
        fn=int(missed.sum()),
        dice=2 * hits / (nr + npred),
        precision=hits / npred,
        recall=hits / nr,
        reference_cm2=nr * area,
        candidate_cm2=npred * area,
        area_diff_cm2=(npred - nr) * area,
        fn_below_hu=int((missed & (hu < -190)).sum()),
        fn_above_hu=int((missed & (hu > -30)).sum()),
        fn_padding_inrange=int((missed & threshold & ~valid).sum()),
        fn_body_gate_inrange=missing_in_range,
        fp_distance_to_fat_le2mm=int((extra & (distance <= 2)).sum()),
        fp_distance_2to5mm=int((extra & (distance > 2) & (distance <= 5)).sum()),
        fp_distance_to_fat_gt5mm=int((extra & (distance > 5)).sum()),
        fp_in_reference_muscle=int((extra & (tag == 1)).sum()),
        hu_threshold_only_dice=2 * int((baseline & reference).sum()) / (int(baseline.sum()) + nr),
        max_corner_error_mm=float(max(errors)),
    )
    assert row["fn"] == sum(
        row[k] for k in ("fn_below_hu", "fn_above_hu", "fn_padding_inrange", "fn_body_gate_inrange")
    )
    if region_metrics is not None:
        row.update(region_metrics(hu, (sy, sx), reference, prediction))
    return row


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("cache", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    members = json.loads((args.cache / "selection.json").read_text())["selected"]
    assert sorted({int(item["case"]) for item in members}) == list(range(1, 6))
    for record in members:
        assert record["role"] in ("ref.nii.gz", "ref.tag", "image.dcm")
        path = args.cache / f"case{record['case']:02d}" / record["role"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == record["sha256"]
    rows = [evaluate(args.cache / f"case{i:02d}") for i in range(1, 6)]
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / "fat_c3.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, rows[0])
        writer.writeheader()
        writer.writerows(rows)
