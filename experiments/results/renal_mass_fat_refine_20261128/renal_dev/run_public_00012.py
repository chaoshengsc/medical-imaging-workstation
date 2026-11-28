"""Score the explicitly authorized original open KiTS23 case using source-native arrays."""

import hashlib
import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path

import nibabel as nib
import numpy as np

from experiments.real_reference_validation.holdout import audit_kidney as data
from workstation_ui import renal_refinement, renal_tracking


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()


def counts(before, after, truth):
    return {
        name: int(region.sum())
        for name, region in (
            ("tp", after & truth),
            ("fp", after & ~truth),
            ("fn", ~after & truth),
            ("tp_gained", ~before & after & truth),
            ("tp_lost", before & ~after & truth),
            ("fp_removed", before & ~after & ~truth),
            ("fp_added", ~before & after & ~truth),
        )
    }


def main(module_path):
    source_base = Path("experiments/.seg3d_cache/real_reference_20261128/holdout")
    case = "case_00012"
    folder = source_base / "kits23" / case
    manifest = {
        r["file"]: r["sha256"]
        for r in json.loads((folder.parent / "selection.json").read_text())
        if r["case"] == case
    }
    ct_path, gt_path = folder / "imaging.nii.gz", folder / "segmentation.nii.gz"
    for path in (ct_path, gt_path):
        assert digest(path) == manifest[path.name]
    shape, affine = data.geometry(ct_path)
    gt_shape, gt_affine = data.geometry(gt_path)
    assert shape == gt_shape
    np.testing.assert_allclose(affine, gt_affine, rtol=0, atol=1e-5)
    with np.load(source_base / "model_cache" / (case + ".npz"), allow_pickle=False) as cache:
        assert str(cache["source_sha256"]) == manifest[ct_path.name]
        assert str(cache["case"]) == case and not bool(cache["used_fallback"])
        np.testing.assert_allclose(affine, cache["affine"], rtol=0, atol=1e-5)
        labels = cache["labels"]
        assert labels.shape == shape
    ct = data.read(ct_path, shape, nib.load(ct_path).dataobj.dtype)
    truth = data.read(gt_path, shape, np.uint8) > 0
    meta = next(
        r
        for r in json.loads((source_base / "kidney_preflight.json").read_text())
        if r["case"] == case
    )
    truth[:, :, : meta["split"]] = False
    slices = np.flatnonzero(truth.any(axis=(1, 2)))
    old = types.ModuleType("approved_old")
    code = subprocess.check_output(
        ["git", "show", "75a8efb:workstation_ui/renal_terminal_branch.py"]
    )
    assert (
        hashlib.sha256(code).hexdigest()
        == "c2d6f52564ce2e778ea77838f579b6d0fcaf1355abc42e022bfb5e2a09985966"
    )
    exec(compile(code, "75a8efb/workstation_ui/renal_terminal_branch.py", "exec"), old.__dict__)
    spec = importlib.util.spec_from_file_location("tested_candidate", module_path)
    candidate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(candidate)
    rows = []
    for fraction in (0.25, 0.5, 0.75):
        z = int(slices[round(fraction * (len(slices) - 1))])
        working = np.zeros(shape, np.uint8)
        from scipy import ndimage

        components, _ = ndimage.label(truth[z])
        areas = np.bincount(components.ravel())
        working[z, components == (1 + areas[1:].argmax())] = 255
        local = renal_tracking.track_renal_seed(ct, working, z, affine=affine)
        outs, diagnostics = [], []
        for module in (old, candidate):
            renal_refinement.discover_renal_branch_planes = module.discover_renal_branch_planes
            output, meta = renal_tracking.fuse_renal_arrays(
                working, local, z, labels, affine, volume=ct
            )
            np.testing.assert_array_equal(output[z], working[z])
            outs.append(output)
            diagnostics.append(meta)
        before, after = outs
        changed = np.flatnonzero(np.any(before != after, axis=(1, 2)))
        expected = slices[-2:]
        np.testing.assert_array_equal(changed, expected)
        assert diagnostics[0]["ct_branch_default_z0"] == diagnostics[1]["ct_branch_default_z0"]
        assert diagnostics[0]["ct_branch_optional_z0"] == diagnostics[1]["ct_branch_optional_z0"]
        for i in expected:
            b, a, t = before[i] != 0, after[i] != 0, truth[i]
            rows.append(
                {
                    "seed_fraction": fraction,
                    "source_seed": z + 1,
                    "source_slice": int(i + 1),
                    "old": counts(b, b, t),
                    "new": counts(b, a, t),
                }
            )
    return {
        "candidate_sha256": digest(Path(module_path)),
        "source_geometry_shape": list(shape),
        "physical_spacing_xyz_mm": np.linalg.norm(affine[:3, :3], axis=0).tolist(),
        "changed_layers_only": True,
        "manual_seed_unchanged": True,
        "rows": rows,
    }


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1]), indent=2, allow_nan=False))
