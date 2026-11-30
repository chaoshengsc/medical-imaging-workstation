"""Pair the two renal acceptance modes at identical native coordinates on 38 disclosed patients."""

import argparse
import ast
import csv
import hashlib
import importlib
import json
import os
import subprocess
import sys
from functools import partial
from pathlib import Path

import nibabel as nib
import numpy as np

OUT = Path(__file__).resolve().parent
ROOT = OUT.parents[3]
CACHE = ROOT / "experiments/.seg3d_cache" / OUT.parent.name / "original"
PREV = ROOT / "experiments/results/renal_mass_fat_refine_20261128"
BASE = "452c3a1f65e774366ec08614132c708453bc7aa2"
CASES = (*range(30), 30, 32, 41, 44, 55, 56, 58, 69)
LAST = {55, 56, 58, 69}
ADDITIONS = (70, 78, 79, 84, 92, 99)
KINDS = ("outside", "parenchyma", "tumor", "cyst", "opposite")


def sha(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def atomic(path, writer, binary=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".partial")
    with tmp.open("wb" if binary else "w", **({} if binary else {"newline": ""})) as stream:
        writer(stream)
    os.replace(tmp, path)


def json_file(path, data):
    atomic(path, lambda f: json.dump(data, f, ensure_ascii=False, indent=2))


def csv_file(path, rows):
    def write(f):
        w = csv.DictWriter(f, rows[0].keys(), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)

    atomic(path, write)


def freeze(name, source):
    dest = CACHE / "packages" / name
    assert not dest.exists() and not (OUT / (name + "_source.json")).exists()
    # Every local product import, including imports nested in methods, is traced.
    queue = {"workstation_ui.__init__", "workstation_ui.renal_tracking"}
    blobs = {}
    while queue:
        module = queue.pop()
        if module in blobs:
            continue
        filename = module.replace(".", "/") + ".py"
        if source is None:
            content = subprocess.check_output(["git", "show", BASE + ":" + filename], cwd=ROOT)
        else:
            content = (source / filename).read_bytes()
        blobs[module] = content
        for node in ast.walk(ast.parse(content)):
            if isinstance(node, ast.ImportFrom):
                assert not node.level, "resolve relative imports explicitly before scoring"
                modules = [node.module]
                if node.module == "workstation_ui":
                    modules += ["workstation_ui." + x.name for x in node.names]
            elif isinstance(node, ast.Import):
                modules = [x.name for x in node.names]
            else:
                continue
            for imp in modules:
                if imp == "workstation_ui":
                    continue
                if (
                    imp.startswith("workstation_ui.")
                    or (ROOT / (imp.replace(".", "/") + ".py")).is_file()
                ):
                    queue.add(imp)
    files = {}
    for module, content in sorted(blobs.items()):
        filename = module.replace(".", "/") + ".py"
        path = dest / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        files[filename] = sha(path)
    json_file(
        OUT / (name + "_source.json"),
        dict(source_commit=BASE if source is None else None, files=files),
    )
    print(sha(OUT / (name + "_source.json")), files, flush=True)


def load_product(name):
    # The historical reference helpers import unrelated UI code at module load.
    # Keep their pure geometry/seed functions, then replace the product package
    # before importing (and verifying) the tracked version used for prediction.
    sys.path[:0] = [str(PREV), str(ROOT)]
    importlib.import_module("score_disclosed_kidneys")
    for module in tuple(sys.modules):
        if module == "workstation_ui" or module.startswith("workstation_ui."):
            del sys.modules[module]
    manifest = OUT / (name + "_source.json")
    files = json.loads(manifest.read_text())["files"]
    dest = (CACHE / "packages" / name).resolve()
    sys.path.insert(0, str(dest))
    tracking = importlib.import_module("workstation_ui.renal_tracking")
    for filename, expected in files.items():
        handle = importlib.import_module(filename[:-3].replace("/", ".").removesuffix(".__init__"))
        assert (
            Path(handle.__file__).resolve() == dest / filename and sha(handle.__file__) == expected
        ), filename
    return tracking, sha(manifest)


def addition_locations(n):
    assert n in ADDITIONS
    suffix = Path("renal_right_mass_85_124") if n in (92, 99) else Path()
    return CACHE.parent / "holdout" / suffix, OUT.parent / "holdout" / suffix


def load_case(n):
    assert n in CASES or n in ADDITIONS
    if str(PREV) not in sys.path:
        sys.path.extend((str(PREV), str(ROOT)))
    import score_disclosed_kidneys as known

    # The packages used by the independent scorer must remain the frozen imports.
    case = f"case_{n:05d}"
    if n in ADDITIONS:
        folder, receipt_dir = addition_locations(n)
        prior = folder / "model_cache" / (case + ".npz")
        expected_prior = next(
            row
            for row in json.loads((receipt_dir / "fixed_model_cache.json").read_text())
            if row["case"] == case
        )
        assert sha(prior) == expected_prior["npz_sha256"]
    elif n in LAST:
        folder = ROOT / "experiments/.seg3d_cache" / PREV.name / "renal_final_from_00045"
        prior = folder / "model_cache" / (case + ".npz")
    else:
        folder, prior = known.paths(n, case)
    root = folder / "kits23" / case
    ctfile, segfile = root / "imaging.nii.gz", root / "segmentation.nii.gz"
    manifest = root.parent / ("public_files.json" if n < 3 else "selection.json")
    expected = {
        e["file"]: e["sha256"] for e in json.loads(manifest.read_text()) if e["case"] == case
    }
    assert sha(ctfile) == expected[ctfile.name] and sha(segfile) == expected[segfile.name]
    data = known.scorer.data
    shape, aff = data.geometry(ctfile)
    refshape, refaff = data.geometry(segfile)
    assert shape == refshape
    np.testing.assert_allclose(aff, refaff, rtol=0, atol=1e-5)
    np.testing.assert_allclose(aff[:3, :3], np.diag(np.diag(aff[:3, :3])), rtol=0, atol=1e-6)
    assert np.all(np.diag(aff[:3, :3]) > 0)
    with np.load(prior, allow_pickle=False) as m:
        labels = m["labels"]
        assert labels.shape == shape and labels.dtype == np.uint8 and not np.any(labels > 24)
        np.testing.assert_allclose(aff, m["affine"], rtol=0, atol=1e-5)
        if n == 8:
            assert (
                expected[ctfile.name]
                == "ae2719417e36da5689aade422a0b94bd896c4b33d7897ff3ab7e30129ae119c6"
            )
            assert sha(prior) == "5536c426ca0c824e7c246d75f60ac52f1c5e853b9b630b7f32718dfbee134515"
        else:
            weights = {
                line.split()[1]: line.split()[0]
                for line in (ROOT / "models/CHECKSUMS.sha256").read_text().splitlines()
                if line.strip() and not line.startswith("#")
            }
            assert str(m["case"]) == case and str(m["source_sha256"]) == expected[ctfile.name]
            assert str(m["axes"]) == "LPS" and not bool(m["used_fallback"])
            assert (
                str(m["graph_sha256"]) == weights["models/organs.onnx"]
                and str(m["weights_sha256"]) == weights["models/organs.onnx.data"]
            )
    seg = data.read(segfile, shape, np.uint8)
    assert np.max(seg) <= 3
    if n < 3:
        split, sides = known.scorer.split_reference(seg), ["left", "right"]
    elif n == 15:
        info = json.loads((folder / "gui_seed_and_geometry.json").read_text())
        split, sides = info["split_sagittal_x"], [info["side"]]
    else:
        info = next(
            x
            for x in json.loads((folder / "kidney_preflight.json").read_text())
            if x["case"] == case
        )
        split, sides = info["split"], info["sides"]
    ct = data.read(ctfile, shape, nib.load(ctfile).dataobj.dtype)
    return ct, seg, labels, aff, split, sides, expected, known.scorer


def tissue_counts(tissue, packed, width):
    totals = np.zeros((len(packed), 5), dtype=np.int64)
    for k in np.flatnonzero(np.any(packed, axis=(1, 2))):
        m = np.unpackbits(packed[k], axis=1, count=width).view(bool)
        totals[k] = np.bincount(tissue[k][m], minlength=5)
    return totals


def metrics(counts, refs, seed, dz):
    renal = counts[:, 1:4].sum(axis=1)
    ref = refs[:, 1:4].sum(axis=1)
    planes = np.flatnonzero(ref)
    tip = planes[-2:]
    pred = np.flatnonzero(counts.sum(axis=1))
    hits = np.flatnonzero(renal)
    assert len(hits) and len(pred)
    fp = counts[:, 0] + counts[:, 4]
    nonseed = np.arange(len(ref)) != seed
    tp = int(renal[nonseed].sum())
    false = int(fp[nonseed].sum())
    missed = int(ref[nonseed].sum()) - tp
    return dict(
        nonseed_tp=tp,
        nonseed_fp=false,
        nonseed_fn=missed,
        nonseed_dice=2 * tp / (2 * tp + false + missed),
        superior_miss_mm=float((planes[-1] - hits[-1]) * dz),
        superior_over_mm=max(0.0, float((pred[-1] - planes[-1]) * dz)),
        inferior_miss_mm=float((hits[0] - planes[0]) * dz),
        inferior_over_mm=max(0.0, float((planes[0] - pred[0]) * dz)),
        fp_above=int(counts[planes[-1] + 1 :].sum()),
        opposite_intersection=int(counts[:, 4].sum()),
        upper2_tp=int(renal[tip].sum()),
        upper2_fp=int(fp[tip].sum()),
        upper2_fn=int(ref[tip].sum() - renal[tip].sum()),
        upper2_tumor_ref=int(refs[tip, 2].sum()),
        upper2_tumor_tp=int(counts[tip, 2].sum()),
        whole_tp=int(renal.sum()),
        whole_fp=int(fp.sum()),
        whole_fn=int(ref.sum() - renal.sum()),
        whole_tumor_tp=int(counts[:, 2].sum()),
        whole_tumor_fn=int(refs[:, 2].sum() - counts[:, 2].sum()),
    )


def compare(base, new, tissue, refs, width, seed):
    changed = np.flatnonzero(np.any(base != new, axis=(1, 2)))
    top = np.flatnonzero(refs[:, 1:4].sum(axis=1))[-2:]
    gain = np.zeros(5, dtype=np.int64)
    loss = gain.copy()
    tipgain = gain.copy()
    tiploss = gain.copy()
    for k in changed:
        assert k != seed
        a = np.unpackbits(base[k], axis=1, count=width).view(bool)
        b = np.unpackbits(new[k], axis=1, count=width).view(bool)
        g = np.bincount(tissue[k][b & ~a], minlength=5)
        l = np.bincount(tissue[k][a & ~b], minlength=5)
        gain += g
        loss += l
        if k in top:
            tipgain += g
            tiploss += l
    fields = dict(
        changed_layers=len(changed), changed_sources_1based=" ".join(str(k + 1) for k in changed)
    )
    for prefix, vec in (
        ("added", gain),
        ("removed", loss),
        ("upper2_added", tipgain),
        ("upper2_removed", tiploss),
    ):
        fields.update({prefix + "_" + t: int(v) for t, v in zip(KINDS, vec, strict=True)})
        fields[prefix + "_fp"] = int(vec[0] + vec[4])
        fields[prefix + "_tp"] = int(vec[1:4].sum())
    return fields


def old_readout(n):
    if n < 30:
        path = PREV / "original/kidneys_accepted" / f"case_{n:05d}.csv"
        methods = {"assisted": "default", "all_optional": "all_optional"}
    else:
        sub = "renal_final_from_00045/accepted_cold" if n in LAST else "renal_disclosed_accepted"
        path = PREV / "holdout" / sub / "renal_candidate.csv"
        methods = {"candidate_default": "default", "candidate_all_optional": "all_optional"}
    with path.open() as stream:
        return {
            (r["side"], float(r["seed_fraction"]), methods[r["method"]]): r
            for r in csv.DictReader(stream)
            if r["case"] == f"case_{n:05d}" and r["method"] in methods
        }


def read_packed(path, shape, seed, source, version):
    with np.load(path, allow_pickle=False) as f:
        assert str(f["version"]) == version and int(f["seed"]) == seed
        assert tuple(f["shape"]) == shape and str(f["source"]) == source
        return f["default"], f["optional_indices"], f["optional_planes"]


def replay(n, tag, tracking, release, second=None):
    folder = OUT / tag
    case = f"case_{n:05d}"
    target = folder / (case + ".csv")
    if target.exists():
        with target.open() as f:
            prior_rows = list(csv.DictReader(f))
        assert prior_rows and all(row["source_manifest_sha256"] == release for row in prior_rows)
        return
    baseline = tag == "baseline"
    prior = old_readout(n) if baseline else {}
    ct, seg, organ, affine, split, sides, sources, scorer = load_case(n)
    rows = []
    for side in sides:
        own, opposite = (
            (slice(split, None), slice(None, split))
            if side == "left"
            else (slice(None, split), slice(split, None))
        )
        tissue = seg.copy()
        other = tissue[:, :, opposite]
        other[other != 0] = 4
        refs = np.array([np.bincount(layer.ravel(), minlength=5) for layer in tissue])
        valid = np.flatnonzero(refs[:, 1:4].sum(axis=1))
        truth = seg[:, :, own] != 0
        for fraction in (0.25,) if n == 15 else (0.5, 0.25, 0.75):
            z = int(valid[round((len(valid) - 1) * fraction)])
            seed = scorer.seed_plane(truth, z, ct.shape, own)
            result = tracking.propose_renal_with_reference(
                ct, seed, z, affine=affine, organ_labels=organ
            )
            assert result.mask.dtype == np.uint8 and result.mask.shape == ct.shape
            np.testing.assert_array_equal(seed[z], result.mask[z])
            packed = np.packbits(result.mask, axis=2)
            opts = {}
            for k, plane in result.optional_cap_planes:
                assert 0 <= k < len(ct) and k not in opts and k != z and not result.mask[k].any()
                assert plane.shape == ct.shape[1:] and plane.dtype == np.uint8 and plane.any()
                assert not np.any((plane != 0) & (plane != 255))
                opts[k] = np.packbits(plane, axis=1)
            used = bool(result.used_model)
            del result, seed
            cache = CACHE / "masks" / (case + "-" + side + "-" + str(fraction) + ".npz")
            shape = ct.shape
            source_masks = CACHE / ("additions/masks" if n in ADDITIONS else "masks")
            assert n not in ADDITIONS or second
            mask_path = cache if baseline else CACHE / "masks" / tag / cache.name
            ii = np.asarray(list(opts), dtype=np.int32)
            vv = (
                np.stack(list(opts.values()))
                if opts
                else np.empty((0, *packed.shape[1:]), dtype=np.uint8)
            )
            atomic(
                mask_path,
                partial(
                    np.savez_compressed,
                    default=packed,
                    optional_indices=ii,
                    optional_planes=vv,
                    shape=shape,
                    seed=z,
                    source=sources["imaging.nii.gz"],
                    manual_source=sources["segmentation.nii.gz"],
                    affine=affine,
                    version=release,
                ),
                binary=True,
            )
            if not baseline:
                old, inds, planes = read_packed(
                    source_masks / cache.name,
                    shape,
                    z,
                    sources["imaging.nii.gz"],
                    sha(OUT / "baseline_source.json"),
                )
            if second:
                old2, inds2, planes2 = read_packed(
                    source_masks / second / cache.name,
                    shape,
                    z,
                    sources["imaging.nii.gz"],
                    sha(OUT / (second + "_source.json")),
                )
            for mode in ("default", "all_optional"):
                if mode == "all_optional":
                    for k, value in opts.items():
                        packed[k] = value
                    if not baseline:
                        old[inds] = planes
                    if second:
                        old2[inds2] = planes2
                counts = tissue_counts(tissue, packed, shape[2])
                fields = metrics(counts, refs, z, affine[2, 2])
                if baseline:
                    ref = prior[side, fraction, mode]
                    for k, prev in (
                        ("nonseed_tp", "tp"),
                        ("nonseed_fp", "fp"),
                        ("nonseed_fn", "fn"),
                        ("upper2_fp", "upper_two_fp"),
                        ("upper2_tp", "upper_two_tp"),
                        ("superior_over_mm", "extra_superior_mm"),
                        ("superior_miss_mm", "missed_superior_mm"),
                    ):
                        assert abs(fields[k] - float(ref[prev])) < 1e-7, (
                            case,
                            side,
                            fraction,
                            mode,
                            k,
                            fields[k],
                            ref[prev],
                        )
                else:
                    fields.update(compare(old, packed, tissue, refs, shape[2], z))
                    if second:
                        fields.update(
                            {
                                "vs2_" + k: v
                                for k, v in compare(old2, packed, tissue, refs, shape[2], z).items()
                            }
                        )
                rows.append(
                    dict(
                        case=case,
                        side=side,
                        fraction=fraction,
                        mode=mode,
                        seed_1based=z + 1,
                        seed_locked=True,
                        source_manifest_sha256=release,
                        model_used=used,
                        optional_planes=len(opts),
                        **fields,
                    )
                )
    assert len(rows) == 2 * len(sides) * (1 if n == 15 else 3)
    csv_file(target, rows)
    print(tag, case, len(rows), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="action", required=True)
    b = sub.add_parser("freeze")
    b.add_argument("tag")
    b.add_argument("source", nargs="?", type=Path)
    s = sub.add_parser("score")
    s.add_argument("tag")
    s.add_argument("--with-candidate2", action="store_true")
    s.add_argument("cases", nargs="*", type=int)
    a = p.parse_args()
    assert a.tag.isidentifier()
    if a.action == "freeze":
        assert (a.tag == "baseline") == (a.source is None)
        freeze(a.tag, a.source)
        return
    tracking, digest = load_product(a.tag)
    if a.with_candidate2:
        assert a.tag not in ("baseline", "candidate1", "candidate2")
    cases = (*CASES, *ADDITIONS) if a.with_candidate2 else CASES
    for n in a.cases or cases:
        replay(n, a.tag, tracking, digest, "candidate2" if a.with_candidate2 else None)


if __name__ == "__main__":
    main()
