"""Stress-test two fixed, mild drawing variations on each originally reported start layer."""
import argparse
import csv
from pathlib import Path
import sys

import numpy as np
from scipy import ndimage

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "original"))
from paired_replay import load_case, load_product


def perturb(plane, spacing_yx, adjustment):
    if adjustment > 0:
        return ndimage.distance_transform_edt(~plane, sampling=spacing_yx) <= adjustment
    inner = ndimage.distance_transform_edt(plane, sampling=spacing_yx) > -adjustment
    parts, count = ndimage.label(inner)
    assert count > 0
    largest = 1 + np.argmax(np.bincount(parts.ravel())[1:])
    return parts == largest


def evaluate(number, tracking, signature):
    ct, seg, organs, affine, split, _, _, scorer = load_case(number)
    ref = seg[:, :, :split] != 0
    occupied = np.flatnonzero(ref.any(axis=(1, 2)))
    tip = occupied[-2:]
    tumor_tip = seg[tip, :, :split] == 2
    spacing = np.linalg.norm(affine[:3, :3], axis=0)
    for fraction in (0.25, 0.5, 0.75):
        z = int(occupied[round(fraction*(len(occupied)-1))])
        seed = scorer.seed_plane(ref, z, ct.shape, slice(None, split))
        original = seed[z] != 0
        for mm in (-1.5, 1.5):
            edited = perturb(original, spacing[[1, 0]], mm)
            seed[z] = edited.astype(np.uint8)*255
            proposed = tracking.propose_renal_with_reference(ct, seed, z, affine=affine, organ_labels=organs)
            assert np.array_equal(seed[z], proposed.mask[z])
            result = proposed.mask != 0
            end = int(np.flatnonzero(result.any(axis=(1, 2)))[-1])
            inside = result[:, :, :split]
            matched = int(np.flatnonzero((inside & ref).any(axis=(1, 2)))[-1])
            false_tip = int(result[tip].sum()) - int((inside[tip] & ref[tip]).sum())
            fields = dict(case=f"{number:05d}", side="right", fraction=fraction, seed_1based=z+1,
                          change_mm=mm, seed_changed_px=int((edited != original).sum()), seed_preserved=True,
                          superior_over_mm=max(0, float((end - occupied[-1])*spacing[2])),
                          superior_miss_mm=float((occupied[-1] - matched)*spacing[2]),
                          tumor_top_two_total=int(tumor_tip.sum()), tumor_top_two_hit=int((inside[tip] & tumor_tip).sum()),
                          whole_kidney_top_two_spurious=false_tip,
                          opposite_overlap=int((result[:, :, split:] & (seg[:, :, split:] != 0)).sum()),
                          source_manifest_sha256=signature)
            yield fields
            del result, inside, proposed


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("frozen_source")
    name = args.parse_args().frozen_source
    assert name.isidentifier()
    tracking, signature = load_product(name)
    records = [row for case in (56,58) for row in evaluate(case, tracking, signature)]
    with (HERE / f"seed_contours_{name}.csv").open("x", newline="") as output:
        writer = csv.DictWriter(output, records[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(records)
    for row in records:
        print(row["case"], row["fraction"], row["change_mm"], row["superior_over_mm"], row["superior_miss_mm"], row["tumor_top_two_hit"])
