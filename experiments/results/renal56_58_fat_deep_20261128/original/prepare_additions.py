"""Recover the original cold masks for the six now-disclosed cases, checking native receipts."""

import csv
import json
from functools import partial

import numpy as np
import paired_replay as p

MODES = ("default", "all_optional")


def rows(path):
    with path.open() as f:
        return list(csv.DictReader(f))


def normalize(both):
    base, full = both
    indices = np.flatnonzero(np.any(base != full, axis=(1, 2)))
    assert not np.any(base[indices])
    return base, indices, full[indices]


def write_mask(path, both, shape, affine, seed, source, version):
    base, indices, planes = normalize(both)
    p.atomic(
        path,
        partial(
            np.savez_compressed,
            default=base,
            optional_indices=indices,
            optional_planes=planes,
            shape=shape,
            seed=seed,
            source=source["imaging.nii.gz"],
            manual_source=source["segmentation.nii.gz"],
            affine=affine,
            version=version,
        ),
        binary=True,
    )


def prepare(n, tracking, digests):
    cache, receipt = p.addition_locations(n)
    cold = receipt / "accepted_cold"
    case = f"case_{n:05d}"
    released = json.loads((cold / "renal_release.json").read_text())
    assert released["manifest_sha256"] == digests[1]
    for tag, variant in (("baseline", "baseline"), ("candidate2", "candidate")):
        signed = json.loads((p.OUT / (tag + "_source.json")).read_text())["files"]
        assert all(released["packages"][variant].get(f) == h for f, h in signed.items())
    reports = [
        {
            (r["side"], float(r["seed_fraction"]), r["method"].split("_", 1)[1]): r
            for r in rows(cold / ("renal_" + v + ".csv"))
            if r["case"] == case and r["method"].startswith(v + "_")
        }
        for v in ("baseline", "candidate")
    ]
    changes = {
        (r["side"], float(r["seed_fraction"]), r["mode"], int(r["source_1based"]) - 1): r
        for r in rows(cold / "renal_changed_voxels.csv")
        if r["case"] == case
    }
    assert all(len(records) == 12 for records in reports)
    ct, seg, prior, aff, split, sides, source, scorer = p.load_case(n)
    outrows = [[], []]
    replays = 0
    for side in sides:
        own, other = (
            (slice(split, None), slice(None, split))
            if side == "left"
            else (slice(None, split), slice(split, None))
        )
        tissue = seg.copy()
        tissue[:, :, other][tissue[:, :, other] != 0] = 4
        refs = np.array([np.bincount(layer.ravel(), minlength=5) for layer in tissue])
        valid = np.flatnonzero(refs[:, 1:4].sum(axis=1))
        for frac in (0.5, 0.25, 0.75):
            z = int(valid[round((len(valid) - 1) * frac)])
            seed = scorer.seed_plane(seg[:, :, own] != 0, z, ct.shape, own)
            stem = f"{case}-{side}-{frac}"
            old = []
            for mode in MODES:
                with np.load(
                    cache / "renal_mask_scratch" / (stem + "-" + mode + ".npz"), allow_pickle=False
                ) as m:
                    old.append(m["packed"])
            changed = any((s, f) == (side, frac) for s, f, _, _ in changes)
            if changed:
                res = tracking.propose_renal_with_reference(
                    ct, seed, z, affine=aff, organ_labels=prior
                )
                new_default = np.packbits(res.mask, axis=2)
                new_full = new_default.copy()
                for k, plane in res.optional_cap_planes:
                    assert not new_full[k].any() and k != z
                    new_full[k] = np.packbits(plane, axis=1)
                new = [new_default, new_full]
                del res
                replays += 1
            else:
                new = old
            for i, mode in enumerate(MODES):
                actual = np.flatnonzero(np.any(new[i] != old[i], axis=(1, 2)))
                expected = {k for s, f, m, k in changes if (s, f, m) == (side, frac, mode)}
                assert set(actual.tolist()) == expected
                for k in actual:
                    curr = np.unpackbits(new[i][k], axis=1, count=ct.shape[2]).view(bool)
                    prev = np.unpackbits(old[i][k], axis=1, count=ct.shape[2]).view(bool)
                    receipt_row = changes[side, frac, mode, k]
                    for mask, prefix in ((curr & ~prev, "gained"), (prev & ~curr, "lost")):
                        c = np.bincount(tissue[k][mask], minlength=5)
                        assert int(c[1:4].sum()) == int(receipt_row[prefix + "_tp"])
                        assert int(c[0] + c[4]) == int(
                            receipt_row[("added" if prefix == "gained" else "removed") + "_fp"]
                        )
                        assert all(
                            int(c[j]) == int(receipt_row[name + "_" + prefix + "_tp"])
                            for j, name in enumerate(("parenchyma", "tumor", "cyst"), 1)
                        )
            for idx, (masks, tag) in enumerate(((old, "baseline"), (new, "candidate2"))):
                path = p.CACHE / "additions/masks" / ("" if idx == 0 else tag) / (stem + ".npz")
                write_mask(path, masks, ct.shape, aff, z, source, digests[idx])
                for j, mode in enumerate(MODES):
                    row = reports[idx][side, frac, mode]
                    assert int(row["seed_1based"]) == z + 1
                    np.testing.assert_array_equal(masks[j][z], np.packbits(seed[z], axis=1))
                    fields = p.metrics(
                        p.tissue_counts(tissue, masks[j], ct.shape[2]), refs, z, aff[2, 2]
                    )
                    mapping = {
                        "nonseed_tp": "tp",
                        "nonseed_fp": "fp",
                        "nonseed_fn": "fn",
                        "upper2_tp": "upper_two_tp",
                        "upper2_fp": "upper_two_fp",
                        "upper2_fn": "upper_two_fn",
                        "upper2_tumor_tp": "last_two_tumor_tp",
                        "upper2_tumor_ref": "last_two_tumor_ref",
                        "whole_tumor_tp": "tumor_tp",
                        "whole_tumor_fn": "tumor_fn",
                        "superior_miss_mm": "missed_superior_mm",
                        "superior_over_mm": "extra_superior_mm",
                        "inferior_miss_mm": "missed_inferior_mm",
                        "inferior_over_mm": "extra_inferior_mm",
                        "fp_above": "superior_extra_voxels",
                        "opposite_intersection": "opposite_kidney_voxels",
                    }
                    for name, history in mapping.items():
                        assert abs(fields[name] - float(row[history])) < 1e-7, (
                            case,
                            side,
                            frac,
                            name,
                        )
                    outrows[idx].append(
                        dict(
                            case=case,
                            side=side,
                            fraction=frac,
                            mode=mode,
                            seed_1based=z + 1,
                            seed_locked=True,
                            source_manifest_sha256=digests[idx],
                            model_used=row["model_used"],
                            optional_planes=row["optional_planes"],
                            **fields,
                        )
                    )
            del seed
    for rec, tag in zip(outrows, ("baseline", "candidate2"), strict=True):
        p.csv_file(p.OUT / "additions" / tag / (case + ".csv"), rec)
    print("cold masks checked", case, "candidate2 recovered starts", replays, flush=True)


if __name__ == "__main__":
    tracking, release = p.load_product("candidate2")
    digests = [p.sha(p.OUT / "baseline_source.json"), release]
    for n in p.ADDITIONS:
        prepare(n, tracking, digests)
