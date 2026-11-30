"""Issue the disclosed-cohort readout receipt after independent full-volume coordinate checks."""

import argparse
import csv
import json
from pathlib import Path

import paired_replay as p
import summarize_third as third


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("prior")
    args = parser.parse_args()
    tag, prior = args.tag, args.prior
    folder = p.OUT / tag
    filename = folder / "original44_gate.json"
    assert not filename.exists()
    data = third.read_all(tag)
    records = [
        folder / name for name in ("REPORT44_CN.md", "summary44.json", "target_seeds_paired.csv",
                                   "changed_native_layers.csv", "case00092_native_layers.csv",
                                   "paired_by_patient.csv", "vs_" + prior + "_audit.json")
    ]
    assert all(path.is_file() for path in records)
    cohort = json.loads((folder / "summary44.json").read_text())
    delta = json.loads((folder / ("vs_" + prior + "_audit.json")).read_text())
    assert len(data) == 512 and (cohort["patients"], cohort["unique_starts"], cohort["modes"]) == (44, 256, 2)
    assert cohort["source_manifest_sha256"] == delta["current_sha256"] == p.sha(p.OUT / (tag + "_source.json"))
    assert delta["checked_two_mode_rows"] == 512
    # A change between these iterations requires review before the earlier real-case audit is transferable.
    assert delta["identical_full_volume_masks"] == 512, "Review all seats changed by the safety repair."
    for mode in ("default", "all_optional"):
        group = cohort["comparators"]["baseline"][mode]["all"]
        assert group["superior_over_mm_increased_starts"] == 0
        assert group["superior_miss_mm_increased_starts"] == 0
        assert group["opposite_assessable_starts"] == 253 and group["opposite_intersection_total"] == 0
        for f in ("0.25", "0.5", "0.75"):
            r = data[("case_00056", "right", f, mode)]
            assert float(r["superior_over_mm"]) == float(r["superior_miss_mm"]) == 0
            r = data[("case_00058", "right", f, mode)]
            assert int(r["upper2_tumor_tp"]) > 0 and int(r["upper2_tumor_ref"]) == 1986
            assert int(r["removed_tp"]) == 0
            r = data[("case_00070", "right", f, mode)]
            assert int(r["changed_layers"]) == 0
        r = data[("case_00092", "right", "0.75", mode)]
        assert int(r["changed_layers"]) == 0 and int(r["vs2_added_tumor"]) == 15011
    for f in ("0.25", "0.5"):
        d, opt = (data["case_00092", "right", f, m] for m in ("default", "all_optional"))
        assert int(d["changed_layers"]) == 0 and int(d["upper2_tumor_tp"]) == 0
        assert opt["changed_sources_1based"] == "75 76"
        assert int(opt["upper2_tumor_tp"]) == 913 and int(opt["added_fp"]) == 5
    with (folder / "changed_native_layers.csv").open() as f:
        n_layers = len(list(csv.DictReader(f)))
    assert n_layers == sum(int(r["changed_layers"]) + int(r["vs2_changed_layers"]) for r in data.values())
    receipt = dict(
        scope="44 previously disclosed development patients, fixed seeds, two user acceptance modes",
        passed=True, source_manifest_sha256=cohort["source_manifest_sha256"],
        previous_manifest_sha256=delta["previous_sha256"], patients=44, fixed_starts=256,
        mode_rows=512, matching_full_volume_masks_vs_prior=delta["identical_full_volume_masks"],
        audited_native_layer_rows_across_two_comparators=n_layers,
        eligible_for_independent_holdout_evaluation=True,
        retained_errors=[
            "case 00056 right lower start adds 12560 extracapsular/background voxels over baseline",
            "case 00058 right upper-two tumor remains incompletely recovered at all three starts",
            "case 00070 right low and high seeds retain a baseline 5 mm superior miss",
            "case 00092 right high start retains a baseline 25 mm superior overrun",
            "case 00092 right low and middle starts recover 913 of 4198 upper-two tumor voxels only after accepting optional layers",
        ],
        evidence_sha256={path.name: p.sha(path) for path in records},
        per_case_csv_sha256={path.name: p.sha(path) for path in sorted(folder.glob("case_*.csv"))},
    )
    assert len(receipt["per_case_csv_sha256"]) == 44
    p.json_file(filename, receipt)
    print(filename, p.sha(filename), flush=True)


if __name__ == "__main__":
    main()
