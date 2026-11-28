"""Summarize matched known-case starts, excluding the manually drawn slice from Dice."""

import argparse
import csv
import json
from pathlib import Path
from statistics import mean


def read(directory):
    entries = {}
    for f in directory.glob("case_*.csv"):
        with f.open() as rows:
            for row in csv.DictReader(rows):
                key = (row["case"], row["side"], row["seed_fraction"], row["method"])
                assert key not in entries
                entries[key] = row
    return entries


def score(base, candidate):
    rows = []
    for key, new in sorted(candidate.items()):
        case, side, frac, method = key
        if method != "assisted":
            continue
        rows.append((case, side, frac, base[key], base[(case, side, frac, "local")], new))
    assert len(rows) == 88 and len({r[0] for r in rows}) == 16
    assert len({k for k in base if k[-1] == "assisted"}) == len(rows)
    metrics = [
        "dice",
        "recall",
        "upper_two_dice",
        "missed_superior_mm",
        "extra_superior_mm",
        "joint_superior_error_mm",
    ]
    out = {"patients": 16, "renal_sides": len({(r[0], r[1]) for r in rows}), "starts": 88}
    for name, ix in (("old_assisted", 3), ("local", 4), ("frozen_candidate", 5)):
        out[name] = {k: mean(float(r[ix][k]) for r in rows) for k in metrics}
        out[name]["max_missed_superior_mm"] = max(float(r[ix]["missed_superior_mm"]) for r in rows)
        out[name]["max_extra_superior_mm"] = max(float(r[ix]["extra_superior_mm"]) for r in rows)
        out[name]["opposite_kidney_overlap_voxels"] = sum(
            int(r[ix]["opposite_kidney_voxels"] or 0) for r in rows
        )
    for name, ix in (("vs_old", 3), ("vs_local", 4)):
        contrasts = {}
        for k in metrics:
            sign = -1 if k.endswith("_mm") else 1
            deltas = [sign * (float(r[5][k]) - float(r[ix][k])) for r in rows]
            contrasts[k] = {
                "improved": sum(d > 1e-10 for d in deltas),
                "worsened": sum(d < -1e-10 for d in deltas),
                "unchanged": sum(abs(d) <= 1e-10 for d in deltas),
                "mean_improvement": mean(deltas),
            }
        out[name] = contrasts

    def decline(prior, local):
        return float(prior["dice"]) < float(local["dice"]) - 1e-10

    out["below_local_transitions"] = {
        name: sum(decline(r[3], r[4]) == old and decline(r[5], r[4]) == new for r in rows)
        for name, old, new in (
            ("still_worse", True, True),
            ("rescued", True, False),
            ("newly_worse", False, True),
            ("still_at_least_local", False, False),
        )
    }
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("baseline", "candidate", "output"):
        p.add_argument(key, type=Path)
    a = p.parse_args()
    result = score(read(a.baseline), read(a.candidate))
    with a.output.open("x") as f:
        json.dump(result, f, indent=2)
        f.write("\n")
