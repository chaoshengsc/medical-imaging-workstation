"""Verify custom threshold compatibility on every disclosed C3 image."""

import argparse
import csv
from pathlib import Path

import numpy as np

from experiments.real_reference_validation.holdout.c3_pair import inspect_pair
from experiments.results.renal56_58_fat_deep_20261128.fat.replay_joint import cohort, sha256
from experiments.results.renal_mass_fat_refine_20261128.fat_dev.replay_v10 import load_module


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("cache", "baseline", "candidate", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    for key in ("baseline-sha", "candidate-sha"):
        parser.add_argument("--" + key, required=True)
    args = parser.parse_args()
    assert sha256(args.baseline) == args.baseline_sha
    assert sha256(args.candidate) == args.candidate_sha
    baseline = load_module(args.baseline, "frozen_custom_baseline")
    candidate = load_module(args.candidate, "frozen_custom_candidate")
    rows = []
    for subject, group, folder in cohort(args.cache):
        _, src, ref, tag, _, corner, tag_corner = inspect_pair(folder)
        assert corner < 0.001 and tag_corner < 0.06 and np.array_equal(ref, tag == 5)
        for lower, upper in [(-190, -40), (-220, -30)]:
            for soft in (True, False):
                old, new = [
                    module.fat_mask(src, lower, upper, soft_tissue_only=soft) != 0
                    for module in (baseline, candidate)
                ]
                rows.append(
                    dict(
                        public_subject=subject,
                        group=group,
                        lower_hu=lower,
                        upper_hu=upper,
                        soft_tissue_only=soft,
                        old_selected=int(old.sum()),
                        new_selected=int(new.sum()),
                        changed_voxels=int((old != new).sum()),
                    )
                )
    assert len(rows) == 180
    assert sha256(args.baseline) == args.baseline_sha
    assert sha256(args.candidate) == args.candidate_sha
    with args.output.open("x", newline="") as file:
        writer = csv.DictWriter(file, rows[0])
        writer.writeheader()
        writer.writerows(rows)
    print("changed voxels", sum(row["changed_voxels"] for row in rows))


if __name__ == "__main__":
    main()
