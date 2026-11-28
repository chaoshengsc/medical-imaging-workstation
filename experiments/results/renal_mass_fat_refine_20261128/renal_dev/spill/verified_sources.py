import hashlib
import json
from pathlib import Path

import nibabel as nib
import numpy as np

from experiments.real_reference_validation.holdout.audit_kidney import geometry, read

p = Path("experiments/.seg3d_cache/renal_mass_fat_refine_20261128")
output = Path("experiments/results/renal_mass_fat_refine_20261128/holdout")


def sha(f):
    h = hashlib.sha256()
    with open(f, "rb") as fid:
        for b in iter(lambda: fid.read(1048576), b""):
            h.update(b)
    return h.hexdigest()


def load(case):
    assert case in ("case_00030", "case_00032", "case_00041", "case_00044")
    info = next(
        x for x in json.loads((p / "kidney_preflight.json").read_text()) if x["case"] == case
    )
    source = p / "kits23" / case
    paths = [source / "imaging.nii.gz", source / "segmentation.nii.gz"]
    manifest = {
        r["file"]: r["sha256"]
        for r in json.loads((source.parent / "selection.json").read_text())
        if r["case"] == case
    }
    aff = np.array(info["affine"])
    shape = tuple(info["shape"])
    for f in paths:
        assert sha(f) == manifest[f.name]
        sh, a = geometry(f)
        assert sh == shape
        np.testing.assert_allclose(a, aff, atol=1e-5, rtol=0)
    with np.load(p / "model_cache" / (case + ".npz"), allow_pickle=False) as m:
        assert (
            str(m["case"]) == case
            and str(m["source_sha256"]) == manifest[paths[0].name]
            and not bool(m["used_fallback"])
            and str(m["axes"]) == "LPS"
        )
        known = {
            v.split()[1]: v.split()[0]
            for v in Path("models/CHECKSUMS.sha256").read_text().splitlines()
            if v.strip() and not v.startswith("#")
        }
        assert (
            str(m["graph_sha256"]) == known["models/organs.onnx"]
            and str(m["weights_sha256"]) == known["models/organs.onnx.data"]
        )
        np.testing.assert_allclose(m["affine"], aff, atol=1e-5, rtol=0)
        label = m["labels"]
        assert label.shape == shape
    return (
        info,
        aff,
        read(paths[0], shape, nib.load(paths[0]).dataobj.dtype),
        read(paths[1], shape, np.uint8),
        label,
    )


def mask(case, side, f, shape):
    with np.load(
        p / "renal_mask_scratch" / f"{case}-{side}-{f}-default.npz", allow_pickle=False
    ) as arch:
        return np.unpackbits(arch["packed"], axis=2, count=shape[2]).astype(bool)
