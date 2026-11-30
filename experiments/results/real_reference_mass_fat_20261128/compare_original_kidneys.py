"""Pair the frozen candidate against the published user-facing baseline on the original cases."""
import csv
import json
import statistics
import sys
from pathlib import Path

PREVIOUS = Path(__file__).resolve().parents[1] / "real_reference_poles_deep_20261128"
MODES = {"assisted": "default", "all_optional": "all_optional", "new_assisted": "default", "new_all_optional": "all_optional"}


def read_rows(paths):
    indexed = {}
    for path in paths:
        with path.open() as stream:
            for row in csv.DictReader(stream):
                mode = MODES.get(row["method"])
                if mode:
                    key = row["case"], row["side"], float(row["seed_fraction"]), mode
                    if key in indexed:
                        raise ValueError(f"Repeated starting contour {key} in {path}")
                    indexed[key] = row
    return indexed


def compare(folder):
    original_paths = list((PREVIOUS / "guarded").glob("*/case_*.csv"))
    original_paths = [p for p in original_paths if p.parent.name in {"original", "disclosed"}]
    original_paths.append(PREVIOUS / "holdout/repaired_holdout_00022_00024/renal_five_paired.csv")
    before = read_rows(original_paths)
    after = read_rows(sorted(folder.glob("case_*.csv")))
    assert len({k[0] for k in before}) == 25 and set(before) == set(after), (len(before), len(after), set(before) ^ set(after))
    scores = ("dice", "recall", "upper_two_dice", "uppermost_dice", "tp", "fp", "fn", "upper_two_tp", "upper_two_fp", "upper_two_fn",
              "uppermost_tp", "uppermost_fp", "uppermost_fn", "missed_superior_mm", "extra_superior_mm", "joint_superior_error_mm",
              "extra_inferior_mm", "opposite_kidney_voxels")
    summary = {}
    changed = []
    for mode in ("default", "all_optional"):
        keys = sorted(k for k in before if k[-1] == mode)
        by_metric = {}
        for metric in scores:
            pairs = [(float(before[k][metric]), float(after[k][metric])) for k in keys if before[k][metric] and after[k][metric]]
            if not pairs:
                continue
            a, b = zip(*pairs)
            delta = [y-x for x, y in pairs]
            by_metric[metric] = dict(pairs=len(pairs), before_mean=statistics.mean(a), after_mean=statistics.mean(b),
                                     before_sum=sum(a), after_sum=sum(b), increased=sum(d>1e-10 for d in delta),
                                     decreased=sum(d< -1e-10 for d in delta), worst_negative=min(delta), largest_positive=max(delta))
        summary[mode] = by_metric
        for k in keys:
            for field in ("seed_1based","reference_first","reference_last","upper_two_reference_voxels"):
                assert int(before[k][field]) == int(after[k][field]), (k, field)
            if any(abs(float(before[k][f])-float(after[k][f]))>1e-10 for f in ("tp","fp","fn","uppermost_tp","upper_two_tp","extra_superior_mm","joint_superior_error_mm")):
                row = dict(case=k[0], side=k[1], seed_fraction=k[2], mode=mode)
                for f in scores:
                    row["old_"+f], row["new_"+f] = before[k][f], after[k][f]
                changed.append(row)
    with (folder/"paired_summary.json").open("x") as out:
        json.dump(summary,out,indent=2)
    if changed:
        with (folder/"changed_starts.csv").open("x",newline="") as out:
            w=csv.DictWriter(out,fieldnames=list(changed[0]))
            w.writeheader()
            w.writerows(changed)
    print("Paired starts",len(before)//2,"cases",len({k[0] for k in before}),"changed mode/starts",len(changed))
    for k,r in summary.items():
        print(k,{f:(r[f]["increased"],r[f]["decreased"],round(r[f]["after_sum"]-r[f]["before_sum"],4)) for f in ("dice","upper_two_tp","upper_two_fp","extra_superior_mm","opposite_kidney_voxels")})


if __name__ == "__main__":
    compare(Path(sys.argv[1]))
