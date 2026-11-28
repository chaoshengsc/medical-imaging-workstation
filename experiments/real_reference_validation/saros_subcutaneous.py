"""Measure the retention of threshold-eligible tissue in manually drawn SAROS compartments."""

import argparse
import csv
import hashlib
import itertools
import json
from pathlib import Path

import nibabel as nib
import numpy as np
import pydicom
import SimpleITK as sitk
from holdout.audit_c3 import load
from scipy import ndimage

from study_data import SeriesVolume


def score_case(folder, observation, models):
    datasets = [pydicom.dcmread(p) for p in sorted((folder / "dicom").glob("*.dcm"))]
    assert {str(d.SeriesInstanceUID) for d in datasets} == {observation["tcia_series_instance_uid"]}
    assert {str(d.PatientID) for d in datasets} == {observation["tcia_case_id"]}
    source = SeriesVolume.from_datasets(datasets)
    assert source.source_binding and source.geometry_binding and source.intensity_unit == "HU"
    native = nib.load(folder / "native_ct.nii.gz")
    manual = nib.load(folder / "body-regions.nii.gz")
    assert native.shape == manual.shape == source.volume.shape[::-1]
    corners = [list(p) + [1] for p in itertools.product(*[(0, n - 1) for n in native.shape])]
    bound_lps = np.diag([-1, -1, 1, 1]) @ manual.affine
    max_error = max(np.linalg.norm((bound_lps @ p - source.affine @ p)[:3]) for p in corners)
    assert max_error < 0.1, max_error
    np.testing.assert_allclose(manual.affine, native.affine, rtol=0, atol=0.0001)
    # Validate voxel layout with the original DICOM reader used by SAROS.
    # The auxiliary conversion wrapper writes stored rows as NIfTI's first axis.
    # Its array is tested explicitly. Only native DICOM and the GDCM-verified
    # source enter scoring, with the independently published label affine.
    wrapped = np.asanyarray(native.dataobj)
    conventional = np.array_equal(wrapped.T, source.volume)
    stored_rows_first = np.array_equal(wrapped.transpose(2, 0, 1), source.volume)
    if not (conventional or stored_rows_first):
        raise ValueError("Unexpected auxiliary conversion layout")
    reader = sitk.ImageSeriesReader()
    files = reader.GetGDCMSeriesFileNames(
        str(folder / "dicom"), observation["tcia_series_instance_uid"]
    )
    assert len(files) == len(datasets)
    reader.SetFileNames(files)
    original = reader.Execute()
    np.testing.assert_array_equal(sitk.GetArrayViewFromImage(original), source.volume)
    for corner in corners:
        position = original.TransformIndexToPhysicalPoint(tuple(int(c) for c in corner[:3]))
        np.testing.assert_allclose(position, (bound_lps @ corner)[:3], atol=0.1, rtol=0)
    ref = np.asanyarray(manual.dataobj).T
    planes = np.flatnonzero(np.any(ref == 3, axis=(1, 2)))
    assert len(planes) and set(np.unique(ref)) <= set(range(14)) | {255}
    outputs = [model.fat_mask(source) != 0 for model in models]
    sy, sx = np.linalg.norm(source.affine[:3, [1, 0]], axis=0)
    for k in planes:
        tissue = ref[k] == 1
        # SAROS delineates a compartment including skin; a matching HU for this
        # workstation indicates threshold eligibility, not voxelwise manual fat GT.
        hu = source.volume[k]
        eligible = tissue & (hu >= -190) & (hu <= -30)
        inner = eligible & (ndimage.distance_transform_edt(tissue, sampling=(sy, sx)) > 2)
        old, new = (m[k] for m in outputs)
        row = dict(
            case=folder.name,
            slice_1based=k + 1,
            max_corner_diff_mm=max_error,
            auxiliary_nifti_xyz_layout_exact=conventional,
            gdcm_voxels_match=True,
            voxel_area_mm2=sx * sy,
            eligible_subcut=int(eligible.sum()),
            eligible_subcut_interior_gt2mm=int(inner.sum()),
        )
        for name, mask in (("old", old), ("new", new)):
            row[name + "_selected"] = int(mask.sum())
            row[name + "_selected_subcut"] = int((mask & eligible).sum())
            row[name + "_selected_deeper_subcut"] = int((mask & inner).sum())
        for name, mask in (("removed", old & ~new), ("added", new & ~old)):
            row[name + "_total"] = int(mask.sum())
            row[name + "_in_subcut"] = int((mask & eligible).sum())
            row[name + "_in_deeper_subcut"] = int((mask & inner).sum())
            row[name + "_in_abdominal_cavity"] = int((mask & (ref[k] == 3)).sum())
        yield row


def main(args):
    protocol = json.loads((args.cached / "preregistration.json").read_text())
    models = [load(f) for f in (args.original, args.candidate)]
    rows = []
    for observation in protocol["cases"]:
        rows.extend(score_case(args.cached / observation["id"], observation, models))
    args.output.parent.mkdir(exist_ok=True, parents=True)
    with args.output.open("x", newline="") as handle:
        writer = csv.DictWriter(handle, rows[0])
        writer.writeheader()
        writer.writerows(rows)
    print(
        len(rows),
        "matched annotated planes",
        [hashlib.sha256(f.read_bytes()).hexdigest() for f in (args.original, args.candidate)],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("cached", "original", "candidate", "output"):
        parser.add_argument(name, type=Path)
    main(parser.parse_args())
