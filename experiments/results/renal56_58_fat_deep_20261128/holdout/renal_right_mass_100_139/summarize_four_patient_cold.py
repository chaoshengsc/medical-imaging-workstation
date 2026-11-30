"""Report all pairs, both annotated terminal slices at midpoint, and unfavorable outcomes."""
import argparse
import csv
from fractions import Fraction
import json
from pathlib import Path


def read(path):
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def write(path, rows):
    with path.open("x", newline="") as f:
        w = csv.DictWriter(f, list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def identity(row):
    return row["case"], row["side"], float(row["seed_fraction"])


def extremes(rows):
    specs = {
        "lowest_last_two_tumor_recall": (min, lambda v: Fraction(int(v["new_last_two_tumor_tp"]), int(v["new_last_two_tumor_ref"])), True),
        "largest_upper_miss_mm": (max, lambda v: float(v["new_missed_superior_mm"]), False),
        "largest_upper_overrun_mm": (max, lambda v: float(v["new_extra_superior_mm"]), False),
        "largest_tip_two_outside_kidney_fp": (max, lambda v: int(v["new_upper_two_fp"]), False),
        "largest_full_volume_added_outside_kidney": (max, lambda v: int(v["whole_added_fp"]), False),
        "largest_full_volume_lost_true_organ": (max, lambda v: int(v["whole_lost_tp"]), False),
        "largest_full_volume_lost_true_tumor": (max, lambda v: int(v["whole_tumor_lost_tp"]), False),
        "largest_contralateral_intersection": (max, lambda v: int(v["new_opposite_kidney_voxels"]), False),
    }
    out = {}
    for name, (func, score, exclude_zero_ref) in specs.items():
        applicable = [v for v in rows if not exclude_zero_ref or (v["affected"] == "True" and int(v["new_last_two_tumor_ref"]))]
        if not applicable:
            out[name] = None
            continue
        value = func(score(v) for v in applicable)
        out[name] = dict(value=float(value), origins_scored=len(applicable), examples=[
            {k: row[k] for k in ("cohort", "case", "side", "origin_percent", "seed_source1", "mode",
                                  "new_last_two_tumor_tp", "new_last_two_tumor_ref", "new_upper_two_fp",
                                  "new_extra_superior_mm", "new_missed_superior_mm", "new_opposite_kidney_voxels",
                                  "whole_gained_tp", "whole_lost_tp", "whole_added_fp", "whole_removed_fp")}
            for row in applicable if score(row) == value])
    return out


def main(root, out):
    pairs = []
    mid = []
    levels = []
    source_freezes = set()
    for cohort, group in (("right_mass", "renal_right_mass_100_139"), ("general", "renal_general_from_115")):
        inputs = root / group
        stage = inputs / "independent_cold"
        release = json.loads((stage / "renal_release.json").read_text())
        source_freezes.add(release["manifest_sha256"])
        geometry = {r["case"]: {s["side"]: s["reference_1based_z"] for s in r["sides"]}
                    for r in json.loads((inputs / "renal_target_native_geometry.json").read_text())}
        detail = {}
        for variant in ("baseline", "candidate"):
            for row in read(stage / f"renal_{variant}.csv"):
                if row["method"].startswith(variant + "_"):
                    detail[(variant, row["method"].removeprefix(variant + "_"), *identity(row))] = row
        group_pairs = read(stage / "retest_each_origin_paired.csv")
        for row in group_pairs:
            record = dict(cohort=cohort, **row)
            pairs.append(record)
            if float(row["origin_percent"]) != 50 or row["affected"] != "True":
                continue
            case, side, mode = row["case"], row["side"], row["mode"]
            k = (mode, case, side, 0.5)
            b, n = detail[("baseline", *k)], detail[("candidate", *k)]
            sources = geometry[case][side]
            assert len(sources) == 2 and int(n["reference_last"]) == sources[-1]
            shared = dict(cohort=cohort, case=case, side=side, mode=mode, seed_source_1based=row["seed_source1"])
            keep = ("last_two_tumor_ref", "last_two_tumor_tp", "last_two_tumor_fn", "upper_two_fp",
                    "missed_superior_mm", "extra_superior_mm", "superior_extra_voxels", "opposite_kidney_voxels",
                    "full_tp", "full_fn", "full_fp")
            mid.append(dict(**shared, penult_source_1based=sources[0], tip_source_1based=sources[1],
                            **{p + "_" + name: v[name] for p, v in (("old", b), ("new", n)) for name in keep},
                            **{s: row[s] for s in ("whole_gained_tp", "whole_lost_tp", "whole_added_fp",
                                                  "whole_removed_fp", "whole_tumor_gained_tp", "whole_tumor_lost_tp")}))
            for key, index in zip(("penult", "tip"), sources, strict=True):
                layers = {"source_1based": index, "terminal_plane": key}
                for p, v in (("old", b), ("new", n)):
                    for field in ("tumor_ref", "tumor_tp", "tumor_fn", "outside_target_kidney_fp"):
                        layers[p + "_" + field] = int(v[key + "_" + field])
                assert layers["old_tumor_ref"] == layers["new_tumor_ref"]
                levels.append(dict(**shared, **layers))
    assert len(source_freezes) == 1 and len(pairs) == 48 and len(mid) == 8 and len(levels) == 16
    assert {(v["case"], v["side"]) for v in mid} == {
        ("case_00109", "right"), ("case_00114", "right"), ("case_00122", "left"), ("case_00144", "left")}
    assert len({(r["case"], r["side"], r["origin_percent"], r["mode"]) for r in pairs}) == 48
    assert {r["mode"] for r in pairs} == {"default", "all_optional"}
    risks = {}
    for mode in ("default", "all_optional"):
        rows = [r for r in pairs if r["mode"] == mode]
        risks[mode] = {
            "patients": len({r["case"] for r in rows}), "side_seed_pairs": len(rows),
            "affected_side_seed_pairs": sum(r["affected"] == "True" for r in rows),
            "pairs_with_added_false_voxels": sum(int(r["whole_added_fp"]) > 0 for r in rows),
            "pairs_with_lost_true_organ": sum(int(r["whole_lost_tp"]) > 0 for r in rows),
            "pairs_with_lost_true_tumor": sum(int(r["whole_tumor_lost_tp"]) > 0 for r in rows),
            "pairs_with_added_upper_overrun_mm": sum(float(r["new_extra_superior_mm"]) > float(r["old_extra_superior_mm"]) for r in rows),
            "pairs_with_new_opposite_kidney_intersection": sum(int(r["new_opposite_kidney_voxels"]) > int(r["old_opposite_kidney_voxels"]) for r in rows),
            "pairs_with_more_missing_superior_mm": sum(float(r["new_missed_superior_mm"]) > float(r["old_missed_superior_mm"]) for r in rows),
            "pairs_with_fewer_tip_tumor_voxels": sum(int(r["new_last_two_tumor_tp"]) < int(r["old_last_two_tumor_tp"]) for r in rows),
            "extremes": extremes(rows),
        }
    write(out / "four_patient_all_origins.csv", pairs)
    write(out / "four_patient_midpoint_absolute.csv", mid)
    write(out / "four_patient_midpoint_each_tip_plane.csv", levels)
    with (out / "four_patient_risks_and_extremes.json").open("x") as f:
        json.dump(dict(manifest_sha256=source_freezes.pop(), modes=risks,
                       interpretation="Four patients. Each mode has 24 correlated kidney/seed pairs; 12 affected and 12 contralateral. Whole organ includes parenchyma, tumor and cyst. Outside-kidney FP in the two upper planes and beyond-extent FP are different outcomes."), f, indent=2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("holdout_root", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    main(args.holdout_root, args.output)
