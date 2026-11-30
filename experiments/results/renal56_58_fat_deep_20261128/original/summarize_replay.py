"""Check native-voxel deltas and summarize both acceptance modes on disclosed cases."""

import argparse
import csv
import hashlib
import io
import json
from collections import Counter
from pathlib import Path

OUT = Path(__file__).resolve().parent
CASES = set(range(31)) | {32, 41, 44, 55, 56, 58, 69}
TARGETS = {
    12: "left",
    30: "left",
    32: "right",
    41: "left",
    44: "left",
    55: "right",
    56: "right",
    58: "right",
    69: "right",
}
FIELDS = ("case", "side", "fraction", "mode")
DELTAS = ("added", "removed", "upper2_added", "upper2_removed")
TISSUES = ("tp", "parenchyma", "tumor", "cyst", "fp", "opposite")


def write(path, rows):
    f = io.StringIO(newline="")
    writer = csv.DictWriter(f, fieldnames=rows[0], lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    text = f.getvalue()
    if path.exists():
        assert path.read_text() == text, path
    else:
        path.write_text(text)


def load(name):
    records = {}
    manifest = hashlib.sha256((OUT / (name + "_source.json")).read_bytes()).hexdigest()
    for n in sorted(CASES):
        with (OUT / name / f"case_{n:05}.csv").open() as f:
            case_rows = list(csv.DictReader(f))
        count = 2 if n == 15 else 6 if n == 5 else 12
        assert len(case_rows) == count, (n, len(case_rows))
        for row in case_rows:
            key = tuple(row[k] for k in FIELDS)
            assert key not in records and row["case"] == f"case_{n:05}"
            assert row["seed_locked"] == "True" and row["source_manifest_sha256"] == manifest
            records[key] = row
    assert len(records) == 440
    return records, manifest


def evaluate(old, new):
    assert old.keys() == new.keys()
    checks = {
        "whole_tp": ("added_tp", "removed_tp"),
        "whole_fp": ("added_fp", "removed_fp"),
        "whole_tumor_tp": ("added_tumor", "removed_tumor"),
        "upper2_tp": ("upper2_added_tp", "upper2_removed_tp"),
        "upper2_fp": ("upper2_added_fp", "upper2_removed_fp"),
        "upper2_tumor_tp": ("upper2_added_tumor", "upper2_removed_tumor"),
        "opposite_intersection": ("added_opposite", "removed_opposite"),
        "nonseed_tp": ("added_tp", "removed_tp"),
        "nonseed_fp": ("added_fp", "removed_fp"),
    }
    for key, r in new.items():
        b = old[key]
        assert b["seed_1based"] == r["seed_1based"]
        assert b["upper2_tumor_ref"] == r["upper2_tumor_ref"]
        for metric, (added, removed) in checks.items():
            assert int(r[metric]) - int(b[metric]) == int(r[added]) - int(r[removed]), (key, metric)
        for pref in DELTAS:
            assert int(r[pref + "_tp"]) == sum(
                int(r[pref + "_" + x]) for x in ("parenchyma", "tumor", "cyst")
            )
        assert (int(r["changed_layers"]) > 0) == any(
            int(r[d + "_" + t]) > 0 for d in ("added", "removed") for t in ("tp", "fp")
        )


def summary(keys, old, new):
    rows = [new[k] for k in keys]
    metrics = {
        "patients": len({r["case"] for r in rows}),
        "starts": len(rows),
        "changed_starts": sum(int(r["changed_layers"]) > 0 for r in rows),
        "changed_patients": len({r["case"] for r in rows if int(r["changed_layers"])}),
    }
    for pref in DELTAS:
        for tissue in TISSUES:
            col = pref + "_" + tissue
            metrics[col] = sum(int(r[col]) for r in rows)
    for metric in (
        "upper2_tumor_tp",
        "nonseed_dice",
        "nonseed_fp",
        "superior_miss_mm",
        "superior_over_mm",
        "inferior_miss_mm",
        "inferior_over_mm",
        "fp_above",
        "opposite_intersection",
    ):
        positive = []
        negative = []
        for k in keys:
            a, b = float(new[k][metric]), float(old[k][metric])
            if a > b:
                positive.append(k)
            if a < b:
                negative.append(k)
        for label, items in (("increased", positive), ("decreased", negative)):
            metrics[metric + "_" + label + "_starts"] = len(items)
            metrics[metric + "_" + label + "_cases"] = sorted({k[0] for k in items})
    metrics["opposite_assessable_starts"] = sum(r["case"] != "case_00005" for r in rows)
    metrics["opposite_intersection_total"] = sum(
        int(r["opposite_intersection"]) for r in rows if r["case"] != "case_00005"
    )
    return metrics


def audit_baseline(records, version):
    from paired_replay import BASE, old_readout

    columns = {
        "seed_1based": "seed_1based",
        "nonseed_tp": "tp",
        "nonseed_fp": "fp",
        "nonseed_fn": "fn",
        "upper2_tp": "upper_two_tp",
        "upper2_fp": "upper_two_fp",
        "upper2_fn": "upper_two_fn",
        "superior_miss_mm": "missed_superior_mm",
        "superior_over_mm": "extra_superior_mm",
        "inferior_miss_mm": "missed_inferior_mm",
        "inferior_over_mm": "extra_inferior_mm",
        "fp_above": "superior_extra_voxels",
        "opposite_intersection": "opposite_kidney_voxels",
        "upper2_tumor_ref": "last_two_tumor_ref",
        "upper2_tumor_tp": "last_two_tumor_tp",
        "whole_tumor_tp": "tumor_tp",
        "whole_tumor_fn": "tumor_fn",
    }
    counts = Counter()
    for n in sorted(CASES):
        for (side, fraction, mode), ref in old_readout(n).items():
            key = f"case_{n:05d}", side, str(fraction), mode
            row = records[key]
            for name, historical in columns.items():
                if ref.get(historical, "") == "":
                    continue
                assert abs(float(row[name]) - float(ref[historical])) < 1e-7, (key, name)
                counts[name] += 1
            assert row["model_used"] == ref.get("model_used", ref.get("used_model"))
            assert row["optional_planes"] == ref.get("optional_planes", ref.get("optional_layers"))
            counts["model_used"] += 1
            counts["optional_planes"] += 1
    assert counts["nonseed_tp"] == 440 and counts["opposite_intersection"] == 434
    result = dict(
        source=version,
        baseline=BASE,
        patients=len(CASES),
        seeds=220,
        scored_rows=len(records),
        checked_matching_historical_rows_per_metric=dict(counts),
        unassessable_contralateral="00005, three starts and two modes",
        mode_rows=dict(Counter(key[-1] for key in records)),
    )
    path = OUT / "baseline_audit.json"
    if path.exists():
        assert json.loads(path.read_text()) == result
    else:
        path.write_text(json.dumps(result, indent=2) + "\n")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("tag")
    a = p.parse_args()
    assert a.tag.isidentifier()
    old, baseline_sha = load("baseline")
    if a.tag == "baseline":
        audit_baseline(old, baseline_sha)
        return
    new, candidate_sha = load(a.tag)
    evaluate(old, new)
    folder = OUT / a.tag
    data = dict(
        prior_commit="452c3a1f65e774366ec08614132c708453bc7aa2",
        baseline_sha=baseline_sha,
        candidate_sha=candidate_sha,
        patients=len(CASES),
        unique_starts=len(new) // 2,
        modes={},
    )
    focus = []
    for mode in ("default", "all_optional"):
        keys = [k for k in sorted(new) if k[3] == mode]
        data["modes"][mode] = dict(
            all=summary(keys, old, new),
            midpoint=summary([k for k in keys if k[2] == "0.5"], old, new),
        )
        for k in keys:
            row = new[k]
            case, side, _, _ = k
            if TARGETS.get(int(case.rsplit("_", 1)[1])) != side:
                continue
            previous = old[k]
            focusrow = {
                col: row[col]
                for col in (*FIELDS, "seed_1based", "changed_layers", "upper2_tumor_ref")
            }
            for col in (
                "upper2_tumor_tp",
                "upper2_tp",
                "upper2_fp",
                "upper2_fn",
                "whole_tumor_tp",
                "whole_fp",
                "whole_fn",
                "superior_miss_mm",
                "superior_over_mm",
                "fp_above",
                "opposite_intersection",
            ):
                focusrow["baseline_" + col] = previous[col]
                focusrow["candidate_" + col] = row[col]
            for pref in DELTAS:
                focusrow.update({pref + "_" + x: row[pref + "_" + x] for x in TISSUES})
            focus.append(focusrow)
    write(folder / "target_paired.csv", focus)
    (folder / "summary.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    lines = [
        "# 已披露肾脏病例复测",
        "",
        f"同一 CT、人工标签、模型缓存和原生几何，逐体素比较基线 `452c3a1` 与候选 `{candidate_sha[:12]}`。共 38 人、220 个起画位置，各核对默认和全选待核层两种模式。00005 仅有一侧人工肾参考，对侧串选统计排除该患者。",
        "",
        "## 所有固定起点",
        "",
        "各列为同模式的配对计数。三处起画的像素数不代表三个不同患者。",
        "",
        "|模式|掩膜改变起点 / 220|变动患者 / 38|找回 / 误删肾实质|找回 / 误删肿瘤|找回 / 误删囊肿|新增 / 清除误选|上越增加 / 减少起点|上端遗漏增加 / 减少起点|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for mode, name in (("default", "默认"), ("all_optional", "全选")):
        m = data["modes"][mode]["all"]
        pairs = [
            f"{m['added_' + x]} / {m['removed_' + x]}"
            for x in ("parenchyma", "tumor", "cyst", "fp")
        ]
        ends = [
            f"{m[x + '_increased_starts']} / {m[x + '_decreased_starts']}"
            for x in ("superior_over_mm", "superior_miss_mm")
        ]
        lines.append(
            "|"
            + "|".join(map(str, [name, m["changed_starts"], m["changed_patients"], *pairs, *ends]))
            + "|"
        )
    for mode, label in (("default", "默认"), ("all_optional", "全选")):
        m = data["modes"][mode]["all"]
        lines.extend(
            (
                "",
                f"{label}模式的 {m['starts']} 个种子均保留手工标注。"
                f"在有对侧人工参考的 {m['opposite_assessable_starts']} 个起点中，"
                f"分割与对侧肾的交集共 {m['opposite_intersection_total']} 个体素。",
            )
        )
    midpoint = data["modes"]["default"]["midpoint"]
    lines.extend(
        (
            "",
            f"仅计默认模式、中段起画的 {midpoint['patients']} 人、{midpoint['starts']} 个肾，"
            f"全卷找回真瘤 {midpoint['added_tumor']}、误删 {midpoint['removed_tumor']}，"
            f"新增肾外误选 {midpoint['added_fp']}、清除 {midpoint['removed_fp']} 个体素。",
        )
    )
    lines += [
        "",
        "## 重点病例中段起画",
        "",
        "命中指人工上端末两层中的真肿瘤，误选为该两层的肾外体素数。末列按超出人工上界、尚未命中人工上界的顺序列出毫米数。",
        "",
        "|病例 / 侧|模式|真瘤分母|命中，旧 → 新|误选，旧 → 新|上越 / 遗漏，旧 → 新（mm）|",
        "|---|---|---:|---:|---:|---:|",
    ]
    for f in sorted(
        (r for r in focus if r["fraction"] == "0.5"),
        key=lambda r: (r["case"], r["mode"] != "default"),
    ):
        values = [
            f["case"].split("_")[1] + (" 左" if f["side"] == "left" else " 右"),
            "默认" if f["mode"] == "default" else "全选",
            f["upper2_tumor_ref"],
        ]
        values.extend(
            f["baseline_" + c] + " → " + f["candidate_" + c]
            for c in ("upper2_tumor_tp", "upper2_fp")
        )
        values.append(
            " → ".join(
                "/".join(f[p + c] for c in ("superior_over_mm", "superior_miss_mm"))
                for p in ("baseline_", "candidate_")
            )
        )
        lines.append("|" + "|".join(values) + "|")
    lines += [
        "",
        "其余起画位置、双侧、全卷组织增删和两种模式的数据见各患者 CSV、[重点病例配对明细](target_paired.csv) 和 [总表](summary.json)。",
    ]
    (folder / "REPORT_CN.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
