"""Test uniform airway dilation against existing C3 truth and SAROS compartment planes."""
import csv
import hashlib
import json
from pathlib import Path

import nibabel as nib
import numpy as np
import pydicom
from scipy import ndimage as ndi

from audit import BASE, CACHED, save_or_verify, inspect_pair, _valid_hu_samples
from experiments.results.renal56_58_fat_deep_20261128.fat.disclosed_283_v12.replay_v12 import disclosed_cases
from study_data import SeriesVolume

PLANES = CACHED.parent / "fat" / "planes"
CACHE = CACHED.parents[1]
RADII = (2, 2.5, 3)


def rings(hu, valid, spacing):
    air, _ = ndi.label(valid & (hu < -600))
    border = np.unique(np.r_[air[0], air[-1], air[:, 0], air[:, -1]])
    internal = (air > 0) & ~np.isin(air, border)
    if not internal.any():
        return {r: np.zeros(hu.shape, bool) for r in RADII}, None
    d_int, near = ndi.distance_transform_edt(~internal, sampling=spacing, return_indices=True)
    d_any = ndi.distance_transform_edt(air == 0, sampling=spacing)
    return {r: (d_any > 1.5) & (d_int <= r) for r in RADII}, near


def c3():
    # Older local filenames used a sequence index; match to verified public CT by bytes.
    def hu_key(hu):
        return hashlib.sha256(np.asarray(hu, dtype="<f4").tobytes()).digest()

    lookup = {}
    for name in PLANES.glob("c3_*.npz"):
        with np.load(name) as data:
            key = hu_key(data["hu"])
            assert key not in lookup
            lookup[key] = name
    refs = {int(r["public_subject"]): r for r in csv.DictReader(
        (BASE / "fat/disclosed_283_v12/final_disclosed55.csv").open()) if r["region"] == "all"}
    v11 = {int(r["public_subject"]): r for r in csv.DictReader(
        (BASE / "fat/joint_c3_45.csv").open()) if r["region"] == "all"}
    rows = []
    for subject, group, source in disclosed_cases(CACHE):
        _, series, gt, tag, spacing, err, tag_error = inspect_pair(source)
        assert np.array_equal(gt, tag == 5) and err < .001 and tag_error < .06
        hu = series.volume[0]
        valid = _valid_hu_samples(hu, series.datasets[0])
        r = refs[subject]
        assert int(r["gt_lost"]) == int(r["gt_recovered"]) == 0
        if subject in v11:
            assert int(v11[subject]["gt_lost"]) == int(v11[subject]["gt_recovered"]) == 0
            with np.load(lookup[hu_key(hu)]) as data:
                for key, native in (("gt", gt), ("hu", hu), ("valid", valid), ("spacing", spacing)):
                    np.testing.assert_array_equal(native, data[key])
                tp = data["soft"] & gt
        else:
            p = source.parent.parent / "fat_predictions_frozen" / f"{subject}.npz"
            with np.load(p, allow_pickle=False) as data:
                np.testing.assert_array_equal(data["source_affine"], series.affine)
                assert str(data["image_sha256"]) == hashlib.sha256((source / "image.dcm").read_bytes()).hexdigest()
                tp = data["soft"] & gt
        assert tp.sum() == int(r["new_tp"])
        extra, _ = rings(hu, valid, spacing)
        for radius, region in extra.items():
            deleted = tp & region
            rows.append(dict(subject=subject, radius_mm=radius, manual_fat_lost=int(deleted.sum()),
                             loss_HU=",".join(map(str, [int(t) for t in hu[deleted]]))))
    assert len(rows) == 55 * len(RADII)
    return rows


def saros():
    root = CACHE / "real_reference_followup_20261128/saros"
    protocol = json.loads((root / "preregistration.json").read_text())
    refs = {(r["case"], int(r["slice_1based"])): r for r in csv.DictReader(
        (BASE / "fat/disclosed_283_v12/final_whole_saros45.csv").open())}
    v11 = {(r["case"], int(r["slice_1based"])): r for r in csv.DictReader(
        (BASE / "fat/joint_saros_45.csv").open())}
    rows = []
    for i, rec in enumerate(protocol["cases"], 1):
        folder = root / rec["id"]
        datasets = [pydicom.dcmread(p) for p in sorted((folder / "dicom").glob("*.dcm"))]
        assert {str(d.SeriesInstanceUID) for d in datasets} == {rec["tcia_series_instance_uid"]}
        series = SeriesVolume.from_datasets(datasets)
        assert series.source_binding and series.geometry_binding and series.intensity_unit == "HU"
        manual = nib.load(folder / "body-regions.nii.gz")
        np.testing.assert_allclose(np.diag([-1, -1, 1, 1]) @ manual.affine, series.affine, rtol=0, atol=.001)
        ref = np.asanyarray(manual.dataobj).T
        assert ref.shape == series.volume.shape
        valid = np.stack([_valid_hu_samples(hu, ds) for hu, ds in zip(series.volume, series.datasets)])
        air = valid & (series.volume < -600)
        marker = np.zeros_like(air)
        marker[:, 0] = air[:, 0]
        marker[:, -1] = air[:, -1]
        marker[:, :, 0] = air[:, :, 0]
        marker[:, :, -1] = air[:, :, -1]
        xy_open = ndi.binary_propagation(marker, mask=air)
        marker.fill(False)
        marker[[0,-1]] = air[[0,-1]]
        end_open = ndi.binary_propagation(marker, mask=air)
        for z in np.flatnonzero(np.any(ref == 3, axis=(1, 2))):
            title = f"SAROS-{i}"
            idx = (title, z+1)
            for receipt in (v11[idx], refs[idx]):
                assert int(receipt["removed_in_subcut"]) == int(receipt["added_in_subcut"]) == 0
            with np.load(PLANES / f"saros_{i}_{z+1:04}.npz") as data:
                hu, spacing, pred, subcut, inside = [data[key] for key in ("hu","spacing","soft","gt","inner")]
                np.testing.assert_array_equal(hu, series.volume[z])
                np.testing.assert_array_equal(valid[z], data["valid"])
                np.testing.assert_array_equal(subcut, ref[z] == 1)
                subcut_tp = pred & subcut
                assert subcut_tp.sum() == int(refs[idx]["new_selected_subcut"])
                extra, near = rings(hu, valid[z], spacing)
                xy_near = xy_open[z][tuple(near)] if near is not None else np.zeros_like(subcut)
                end_near = end_open[z][tuple(near)] if near is not None else np.zeros_like(subcut)
                for radius, region in extra.items():
                    loss = subcut_tp & region
                    rows.append(dict(case=title, slice_1based=int(z+1), radius_mm=radius,
                                     subcut_HU_candidates_lost=int(loss.sum()),
                                     subcut_above_2mm_interior_lost=int((loss & inside).sum()),
                                     nearest_gas_connects_xy_through_stack=int((loss & xy_near).sum()),
                                     nearest_gas_reaches_stack_end_only=int((loss & ~xy_near & end_near).sum()),
                                     nearest_gas_fully_enclosed_in_stack=int((loss & ~xy_near & ~end_near).sum())))
    assert len(rows) == 45 * len(RADII)
    return rows


if __name__ == "__main__":
    for label, collect in (("known55_cavity_safety.csv", c3), ("saros45_cavity_safety.csv", saros)):
        data = collect()
        save_or_verify(label, data)
