import argparse
import csv
import gc
import gzip
import json
import os
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import nibabel as nib
import numpy as np
import SimpleITK as sitk
from scipy import ndimage

root = Path(os.environ.get("MUI_KITS_REFERENCE_CACHE", Path(__file__).resolve().parent))


def geometry(path):
    header = sitk.ImageFileReader()
    header.SetFileName(str(path))
    header.ReadImageInformation()
    shape = tuple(header.GetSize())
    dr = np.reshape(header.GetDirection(), (3, 3))
    basis = dr @ np.diag(header.GetSpacing())
    assert np.allclose(dr, [[0, 0, 1], [0, 1, 0], [-1, 0, 0]], atol=1e-6), dr
    aff = np.eye(4)
    aff[:3, 3] = np.asarray(header.GetOrigin()) + basis[:, 0] * (shape[0] - 1)
    aff[:3, :3] = basis[:, [2, 1, 0]] * np.array([1, 1, -1])
    return shape, aff


def native_columns(path, shape):
    proxy = nib.load(path).dataobj
    assert tuple(shape) == proxy.shape and proxy.slope == 1.0 and proxy.inter == 0
    with gzip.open(path, "rb") as f:
        f.seek(proxy.offset)
        for _x in range(shape[2]):
            data = f.read(shape[0] * shape[1] * proxy.dtype.itemsize)
            yield np.frombuffer(data, dtype=proxy.dtype).reshape(shape[1], shape[0])[:, ::-1].T
        assert not f.read(1)


def read(path, shape, ctype):
    # Preserve the stored dtype. Transpose a small block at a time into contiguous
    # axial rows, so all subsequent scoring and tracking traverse native planes.
    arr = np.empty(shape, dtype=ctype, order="C")
    from itertools import islice

    planes = iter(native_columns(path, shape))
    for start in range(0, shape[2], 16):
        block = list(islice(planes, 16))
        arr[:, :, start : start + len(block)] = np.stack(block, axis=-1)
    assert next(planes, None) is None
    return arr


def dose(path, shape):
    counts = []
    zm = []
    ym = []
    for plane in native_columns(path, shape):
        positive = plane != 0
        counts.append(np.count_nonzero(positive))
        if positive.any():
            for a, m in [(0, zm), (1, ym)]:
                idx = np.flatnonzero(positive.any(axis=1 - a))
                m.append((int(idx[0]), int(idx[-1])))
    occupied = np.flatnonzero(counts)
    assert len(occupied)
    return (
        np.array(counts),
        [int(occupied[0]), int(occupied[-1])],
        [min(k[0] for k in zm), max(k[1] for k in zm)],
        [min(k[0] for k in ym), max(k[1] for k in ym)],
    )


def preflight(d):
    img = d / "imaging.nii.gz"
    seg = d / "segmentation.nii.gz"
    shape, aff = geometry(img)
    counts, xb, zb, yb = dose(seg, shape)
    grouped = {}
    for file in [seg] + sorted(d.glob("kidney_instance*.nii.gz")):
        s, a = geometry(file)
        assert s == shape
        np.testing.assert_allclose(aff, a, rtol=0, atol=0.00001)
        if file == seg:
            continue
        _, xx, zz, yy = dose(file, shape)
        k = file.name.split("_")[1]
        grouped.setdefault(k, []).append(dict(x=xx, z=zz, y=yy))
    assert all(len(v) == 3 for v in grouped.values())
    gs = sorted(
        (
            [min(v["x"][0] for v in group), max(v["x"][1] for v in group), key]
            for key, group in grouped.items()
        )
    )
    occupied = np.flatnonzero(counts)
    gaps = np.flatnonzero(np.diff(occupied) > 1)
    substantial = [
        int((occupied[i] + occupied[i + 1]) // 2)
        for i in gaps
        if 0.1 < counts[: (occupied[i] + occupied[i + 1]) // 2].sum() / counts.sum() < 0.9
    ]
    if len(gs) == 2:
        assert len(substantial) == 1 and gs[0][1] < substantial[0] < gs[1][0], (gs, substantial)
        split = substantial[0]
        sides = ["right", "left"]
        assert counts[split] == 0
    else:
        assert len(gs) == 1 and not substantial, (gs, substantial)
        # The single referenced kidney and all of its three manual contours must
        # lie on the same side of the scan physical center, with no opposite voxels.
        split = shape[2] // 2
        assert (xb[1] < split and gs[0][1] < split) or (xb[0] >= split and gs[0][0] >= split), (
            xb,
            gs,
            split,
        )
        sides = ["right" if xb[1] < split else "left"]
    return dict(
        case=d.name,
        shape=shape,
        affine=aff.tolist(),
        semantic_x=xb,
        semantic_z=zb,
        instance_bounds=grouped,
        split=split,
        sides=sides,
    )


def load(path):
    spec = spec_from_file_location("frozen_" + path.stem, path)
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def evaluate(d, pre, models, fractions):
    shape = tuple(pre["shape"])
    aff = np.array(pre["affine"])
    split = pre["split"]
    # Lossless int16 conversion would depend on range and integrality. Preserve CT's native values.
    dtype = nib.load(d / "imaging.nii.gz").dataobj.dtype
    ct = read(d / "imaging.nii.gz", shape, dtype)
    assert np.isfinite(ct.min()) and ct.min() < -500 and ct.max() > 100
    seg = read(d / "segmentation.nii.gz", shape, "uint8")
    assert set(np.unique(seg)) <= {0, 1, 2, 3}
    records = json.loads((root / "kits23/selection.json").read_text())
    entry = next(r for r in records if r["case"] == d.name and r["file"] == "imaging.nii.gz")
    # Evaluation adapter for official research HU NIfTI; identity is the verified image digest.
    source = SimpleNamespace(
        modality="CT",
        intensity_unit="HU",
        volume=ct,
        affine=aff,
        geometry=SimpleNamespace(hu_calibrated=True),
        source_binding={"official_kits23_case": d.name, "sha256": entry["sha256"]},
        geometry_binding={"native_lps_affine": aff.tolist(), "shape_zyx": list(shape)},
    )
    for side in pre["sides"]:
        sl, opp = (
            (slice(None, split), slice(split, None))
            if side == "right"
            else (slice(split, None), slice(None, split))
        )
        gt = seg[:, :, sl] != 0
        g = gt.sum(axis=(1, 2))
        zref = np.flatnonzero(g)
        for fraction in fractions:
            z = int(zref[round((len(zref) - 1) * fraction)])
            labels, n = ndimage.label(gt[z])
            use = 1 + np.argmax(np.bincount(labels.ravel())[1:])
            seed = np.zeros(shape, np.uint8)
            seed[z, :, sl] = 255 * (labels == use)
            seed_n = int(np.count_nonzero(seed[z]))
            for name, m in models:
                pred = (
                    m.propagate_renal_ct(source, seed, z)
                    if name == "candidate"
                    else m.propagate_seed(ct, seed, z, affine=aff)
                )
                assert np.array_equal(pred[z], seed[z])
                pcounts = []
                overlap = []
                opposite = 0
                otherhalf = 0
                for k, plane0 in enumerate(pred):
                    plane = plane0 != 0
                    pcounts.append(int(plane.sum()))
                    overlap.append(int(np.count_nonzero(plane[:, sl] & gt[k])))
                    if pcounts[-1]:
                        otherhalf += int(plane[:, opp].sum())
                        opposite += int(np.count_nonzero(plane[:, opp] & (seg[k, :, opp] != 0)))
                pcounts = np.array(pcounts)
                overlap = np.array(overlap)
                pz = np.flatnonzero(pcounts)
                hit = np.flatnonzero(overlap)
                ns = np.arange(shape[0]) != z
                tp = int(sum(overlap[ns]))
                fp = int(np.sum(pcounts[ns]) - tp)
                fn = int(np.sum(g[ns]) - tp)
                yield (
                    name,
                    dict(
                        case=d.name,
                        side=side,
                        seed_fraction=fraction,
                        seed_slice_1based=z + 1,
                        seed_lps_s_mm=aff[2, 3] + z * aff[2, 2],
                        seed_reference_voxels=int(g[z]),
                        seed_voxels=seed_n,
                        reference_layers=len(zref),
                        reference_first=int(zref[0]) + 1,
                        reference_last=int(zref[-1]) + 1,
                        pred_first=int(pz[0]) + 1,
                        pred_last=int(pz[-1]) + 1,
                        hit_layers=len(hit),
                        missed_layers=len(zref) - len(hit),
                        missed_inferior=int(np.count_nonzero(zref < hit[0])),
                        missed_superior=int(np.count_nonzero(zref > hit[-1])),
                        missed_interior=int(
                            np.sum(
                                (g > 0)
                                & (overlap == 0)
                                & (np.arange(shape[0]) >= hit[0])
                                & (np.arange(shape[0]) <= hit[-1])
                            )
                        ),
                        extra_layers=int(np.sum((g == 0) & (pcounts > 0))),
                        extra_inferior=int(np.sum(pz < zref[0])),
                        extra_superior=int(np.sum(pz > zref[-1])),
                        extra_layer_voxels=int(pcounts[g == 0].sum()),
                        nonseed_tp=tp,
                        nonseed_fp=fp,
                        nonseed_fn=fn,
                        nonseed_dice=2 * tp / (2 * tp + fp + fn),
                        nonseed_recall=tp / (tp + fn),
                        nonseed_precision=tp / (tp + fp) if tp + fp else "",
                        all_dice=2 * overlap.sum() / (g.sum() + pcounts.sum()),
                        opposite_kidney_voxels=opposite if len(pre["sides"]) == 2 else "NA",
                        opposite_hemispace_voxels=otherhalf,
                    ),
                )
                del pred
                gc.collect()
            del seed
        del gt
    del ct, seg
    gc.collect()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", type=Path)
    ap.add_argument("--candidate", type=Path)
    ap.add_argument("--candidate-output", type=Path)
    ap.add_argument("--baseline-output", type=Path)
    ap.add_argument("--case", action="append")
    ap.add_argument("--fractions", type=float, nargs="+", default=[0.5, 0.25, 0.75])
    args = ap.parse_args()
    cases = [
        root / "kits23" / c
        for c in (args.case or json.loads((root / "protocol.json").read_text())["cases"])
    ]
    if not args.candidate and not args.baseline:
        out = []
        for d in cases:
            out.append(preflight(d))
            print("verified", d.name, flush=True)
        (root / "kidney_preflight.json").write_text(json.dumps(out, indent=2))
        sys.exit(0)
    pre = {k["case"]: k for k in json.loads((root / "kidney_preflight.json").read_text())}
    models = [
        (name, load(path))
        for name, path in [("baseline", args.baseline), ("candidate", args.candidate)]
        if path is not None
    ]
    output = {}
    files = {}
    try:
        for d in cases:
            for name, r in evaluate(d, pre[d.name], models, args.fractions):
                if name not in files:
                    custom_path = (
                        args.candidate_output if name == "candidate" else args.baseline_output
                    )
                    path = custom_path or root / ("kidney_" + name + ".csv")
                    files[name] = path.open("x", newline="")
                    output[name] = csv.DictWriter(files[name], r.keys())
                    output[name].writeheader()
                output[name].writerow(r)
                files[name].flush()
                print("scored", d.name, r["side"], r["seed_fraction"], name, flush=True)
    finally:
        for f in files.values():
            f.close()
