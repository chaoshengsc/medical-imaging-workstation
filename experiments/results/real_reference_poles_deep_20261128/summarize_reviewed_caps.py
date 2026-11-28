"""Compare the revised automatic and optional terminals on all disclosed starts."""

import csv
import json
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parent
METRICS = (
    "dice",
    "recall",
    "upper_two_dice",
    "uppermost_dice",
    "missed_superior_mm",
    "extra_superior_mm",
    "joint_superior_error_mm",
)


def load(files):
    rows = []
    for p in files:
        with p.open() as g:
            rows.extend(csv.DictReader(g))
    return rows


def by_start(items, methods):
    result = {}
    for row in items:
        method = methods.get(row["method"])
        if method is None:
            continue
        key = (row["case"], row["side"], float(row["seed_fraction"]))
        group = result.setdefault(key, {})
        assert method not in group
        group[method] = row
    return result


def consolidate(*groups):
    joined = {}
    for group in groups:
        for key, methods in group.items():
            bundle = joined.setdefault(key, {})
            assert not (bundle.keys() & methods.keys())
            bundle.update(methods)
    assert all(len(x) == 5 for x in joined.values())
    return joined


def summarize(cohort):
    out = {
        "patients": len({k[0] for k in cohort}),
        "sides": len({k[:2] for k in cohort}),
        "starts": len(cohort),
    }
    for method in ("local", "original", "first_repair", "automatic", "all_optional"):
        rs = [v[method] for v in cohort.values()]
        means = {k: mean(float(x[k]) for x in rs) for k in METRICS if all(x.get(k) for x in rs)}
        means["max_missed_superior_mm"] = max(float(r["missed_superior_mm"]) for r in rs)
        means["max_extra_superior_mm"] = max(float(r["extra_superior_mm"]) for r in rs)
        means["opposite_kidney_voxels"] = sum(int(r["opposite_kidney_voxels"] or 0) for r in rs)
        out[method] = means
    for baseline in ("original", "first_repair", "local"):
        comparison = {}
        for k in METRICS:
            if not all(g[baseline].get(k) for g in cohort.values()):
                continue
            sign = -1 if k.endswith("_mm") else 1
            deltas = [
                sign * (float(g["automatic"][k]) - float(g[baseline][k])) for g in cohort.values()
            ]
            comparison[k] = [
                sum(d > 1e-10 for d in deltas),
                sum(d < -1e-10 for d in deltas),
                sum(abs(d) <= 1e-10 for d in deltas),
            ]
        out["automatic_vs_" + baseline] = comparison
    offers = [g["automatic"] for g in cohort.values()]
    out["optional_proposals"] = {
        k: sum(int(r[k]) for r in offers)
        for k in (
            "optional_layers",
            "optional_layers_with_overlap",
            "optional_added_tp",
            "optional_added_fp",
        )
    }
    out["optional_proposals"]["starts_with_offers"] = sum(
        int(r["optional_layers"]) > 0 for r in offers
    )
    return out


def main():
    first = ROOT / "kidney_original"
    guarded = ROOT / "guarded"
    start_names = {"local": "local", "assisted": "original"}
    new_names = {"assisted": "automatic", "all_optional": "all_optional"}
    original = consolidate(
        by_start(load(sorted((first / "baseline").glob("*.csv"))), start_names),
        by_start(load(sorted((first / "frozen").glob("*.csv"))), {"assisted": "first_repair"}),
        by_start(load(sorted((guarded / "original").glob("*.csv"))), new_names),
    )
    held = ROOT / "holdout"
    files = (
        held / "renal_five_paired.csv",
        held / "replication_00019_00021" / "renal_five_paired.csv",
    )
    former = consolidate(
        by_start(
            load(files),
            {"local": "local", "old_assisted": "original", "new_assisted": "first_repair"},
        ),
        by_start(load(sorted((guarded / "disclosed").glob("*.csv"))), new_names),
    )
    assert len(original) == 88 and len(former) == 36
    result = {
        "field_order": ["improved", "worsened", "tied"],
        "original_16": summarize(original),
        "disclosed_6": summarize(former),
    }
    with (guarded / "paired_summary.json").open("x") as f:
        json.dump(result, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()
