"""Verify and tabulate each altered native slice for the 44 previously disclosed cases."""

import argparse
import csv
from collections import defaultdict
from pathlib import Path

import numpy as np

import paired_replay as replay
import summarize_third as third


def masks(case_number, case, side, fraction, version, sources, affine, shape, seed):
    cache = replay.CACHE / "masks"
    if version in ("candidate2", "baseline") and case_number in replay.ADDITIONS:
        cache = replay.CACHE / "additions/masks"
    if version != "baseline":
        cache = cache / version
    path = cache / f"{case}-{side}-{fraction}.npz"
    with np.load(path, allow_pickle=False) as f:
        assert str(f["version"]) == replay.sha(replay.OUT / (version + "_source.json"))
        assert tuple(f["shape"]) == shape and int(f["seed"]) == seed
        assert str(f["source"]) == sources["imaging.nii.gz"]
        if version == "baseline" and case_number in replay.CASES:
            # These original masks bind the CT checksum, grid shape and native seed.
            # load_case independently checks both NIfTI hashes and matching affines.
            assert "manual_source" not in f and "affine" not in f
        else:
            assert str(f["manual_source"]) == sources["segmentation.nii.gz"]
            np.testing.assert_allclose(affine, f["affine"], rtol=0, atol=1e-5)
        return f["default"], f["optional_indices"], f["optional_planes"]


def count(labels, prediction):
    counts = np.bincount(labels[prediction], minlength=5)
    return {
        "tp": int(counts[1:4].sum()),
        "fp": int(counts[0] + counts[4]),
        "parenchyma": int(counts[1]),
        "tumor": int(counts[2]),
        "cyst": int(counts[3]),
        "opposite": int(counts[4]),
    }


def compare_previous(tag, prior, final):
    earlier = third.read_all(prior)
    assert earlier.keys() == final.keys()
    roots = [replay.CACHE / "masks" / v for v in (prior, tag)]
    versions = [replay.sha(replay.OUT / (v + "_source.json")) for v in (prior, tag)]
    identical = 0
    changed_rows = []
    for case in sorted({key[0] for key in final}):
        n = int(case[-5:])
        manual = None
        starts = [(side, frac) for c, side, frac, mode in final if c == case and mode == "default"]
        for side, frac in starts:
            stem = f"{case}-{side}-{frac}.npz"
            with np.load(roots[0] / stem, allow_pickle=False) as a, np.load(roots[1] / stem, allow_pickle=False) as b:
                for key in ("shape", "seed", "source", "manual_source", "affine"):
                    np.testing.assert_array_equal(a[key], b[key])
                assert str(a["version"]) == versions[0] and str(b["version"]) == versions[1]
                seed = int(a["seed"])
                width = int(a["shape"][2])
                masks = [a["default"], b["default"]]
                for mode in ("default", "all_optional"):
                    k = (case, side, frac, mode)
                    assert int(earlier[k]["seed_1based"]) == int(final[k]["seed_1based"]) == seed + 1
                    if mode == "all_optional":
                        for f, mask in zip((a, b), masks, strict=True):
                            mask[f["optional_indices"]] = f["optional_planes"]
                    if np.array_equal(*masks):
                        identical += 1
                        continue
                    if manual is None:
                        image, manual, model, affine, split, sides, source, scorer = replay.load_case(n)
                        del image, model, scorer
                    labels = manual.copy()
                    opposite = labels[:, :, :split] if side == "left" else labels[:, :, split:]
                    opposite[opposite != 0] = 4
                    refs = np.array([np.bincount(layer.ravel(), minlength=5) for layer in labels])
                    result = replay.compare(*masks, labels, refs, width, seed)
                    changed_rows.append(dict(case=case, side=side, fraction=frac, mode=mode,
                                             seed_1based=seed + 1, **result))
    assert identical + len(changed_rows) == 512
    report = dict(previous=prior, current=tag, previous_sha256=versions[0],
                  current_sha256=versions[1], checked_patients=44, checked_unique_starts=256,
                  checked_two_mode_rows=512, identical_full_volume_masks=identical,
                  changed_full_volume_masks=len(changed_rows), changes=changed_rows)
    output = replay.OUT / tag / ("vs_" + prior + "_audit.json")
    assert not output.exists()
    replay.json_file(output, report)
    print(f"{prior} to {tag}: {identical}/512 voxel-identical masks, {len(changed_rows)} changed mode results")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("--prior")
    args = parser.parse_args()
    tag = args.version
    final = third.read_all(tag)
    if args.prior:
        compare_previous(tag, args.prior, final)
    rows = []
    pairs = 0
    for case in sorted({r[0] for r in final}):
        changing = [(side, frac) for case_id, side, frac, mode in final
                    if case_id == case and mode == "default" and any(
                        int(final[case, side, frac, m][prefix + "changed_layers"])
                        for prefix in ("", "vs2_") for m in ("default", "all_optional"))]
        if not changing:
            continue
        n = int(case[-5:])
        ct, ref, organ, affine, split, sides, sources, _ = replay.load_case(n)
        shape = ct.shape
        del ct, organ
        for side, frac in changing:
            assert side in sides
            labels = ref.copy()
            other = labels[:, :, :split] if side == "left" else labels[:, :, split:]
            other[other != 0] = 4
            present = np.flatnonzero(np.any((labels >= 1) & (labels <= 3), axis=(1, 2)))
            seed = int(final[case, side, frac, "default"]["seed_1based"]) - 1
            versions = {v: masks(n, case, side, frac, v, sources, affine, shape, seed)
                        for v in ("baseline", "candidate2", tag)}
            for mode in ("default", "all_optional"):
                if mode == "all_optional":
                    for packed, ii, vv in versions.values():
                        packed[ii] = vv
                after = versions[tag][0]
                entry = final[case, side, frac, mode]
                for ref_version, prefix in (("baseline", ""), ("candidate2", "vs2_")):
                    before = versions[ref_version][0]
                    changed = np.flatnonzero(np.any(before != after, axis=(1, 2)))
                    expected = [int(z) for z in entry[prefix + "changed_sources_1based"].split()]
                    assert list(changed + 1) == expected and seed not in changed
                    totals = defaultdict(int)
                    for k in changed:
                        old = np.unpackbits(before[k], axis=1, count=shape[2]).view(bool)
                        new = np.unpackbits(after[k], axis=1, count=shape[2]).view(bool)
                        row = dict(case=case, side=side, fraction=frac, mode=mode,
                                   comparator=ref_version, seed_1based=seed + 1,
                                   source_1based=int(k + 1), dz_mm=float(affine[2, 2]),
                                   superior_ref_1based=int(present[-1] + 1),
                                   signed_mm_from_superior_ref=float((k - present[-1]) * affine[2, 2]),
                                   upper_two_reference=bool(k in present[-2:]))
                        for name, mask in (("before", old), ("after", new), ("added", new & ~old),
                                           ("removed", old & ~new)):
                            for kind, value in count(labels[k], mask).items():
                                row[name + "_" + kind] = value
                                if name in ("added", "removed"):
                                    totals[name + "_" + kind] += value
                                    if k in present[-2:]:
                                        totals["upper2_" + name + "_" + kind] += value
                        for kind in ("tp", "fp", "parenchyma", "tumor", "cyst", "opposite"):
                            assert row["after_" + kind] - row["before_" + kind] == row["added_" + kind] - row["removed_" + kind]
                        rows.append(row)
                    for column, total in totals.items():
                        assert int(entry[prefix + column]) == total, (case, side, frac, mode, column)
                    pairs += 1
    assert rows and sum(int(r["changed_layers"]) + int(r["vs2_changed_layers"]) for r in final.values()) == len(rows)
    old = third.read_all("baseline")
    second = third.read_all("candidate2")
    target_rows = []
    target_sides = {"case_00012": "left", "case_00056": "right", "case_00058": "right",
                    "case_00070": "right", "case_00092": "right", "case_00099": "right"}
    fields = ("upper2_tumor_ref", "upper2_tumor_tp", "upper2_fp", "upper2_fn", "superior_miss_mm",
              "superior_over_mm", "whole_tumor_tp", "whole_fp", "nonseed_dice")
    for key, result in sorted(final.items()):
        case, side, fraction, mode = key
        if target_sides.get(case) != side:
            continue
        record = dict(case=case, side=side, fraction=fraction, mode=mode,
                      seed_1based=int(result["seed_1based"]))
        for version, row in (("baseline", old[key]), ("candidate2", second[key]), (tag, result)):
            record.update({version + "_" + k: row[k] for k in fields})
        for prefix, comparator in (("", "baseline"), ("vs2_", "candidate2")):
            for change in ("added", "removed", "upper2_added", "upper2_removed"):
                for tissue in ("parenchyma", "tumor", "cyst", "fp"):
                    field = change + "_" + tissue
                    record["vs_" + comparator + "_" + field] = result[prefix + field]
        target_rows.append(record)
    assert len(target_rows) == 36
    target_path = replay.OUT / tag / "target_seeds_paired.csv"
    with target_path.open("x", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=target_rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(target_rows)

    output = replay.OUT / tag / "changed_native_layers.csv"
    with output.open("x", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(final)} paired results per comparator, {pairs} audited mode/comparator combinations on affected starts, {len(rows)} native slice rows, {replay.sha(output)}")


if __name__ == "__main__":
    main()
