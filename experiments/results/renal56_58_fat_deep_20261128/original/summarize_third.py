"""Summarize 44 disclosed cases over two independent full-volume coordinate comparisons."""

import argparse
import csv

import numpy as np
import paired_replay as p
import summarize_replay as summary


def read_all(tag):
    records = {}
    version = p.sha(p.OUT / (tag + "_source.json"))
    for n in (*p.CASES, *p.ADDITIONS):
        folder = (
            p.OUT / "additions" / tag
            if n in p.ADDITIONS and tag in ("baseline", "candidate2")
            else p.OUT / tag
        )
        with (folder / f"case_{n:05}.csv").open() as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == (2 if n == 15 else 6 if n == 5 else 12)
        for r in rows:
            assert (
                r["case"] == f"case_{n:05}"
                and r["source_manifest_sha256"] == version
                and r["seed_locked"] == "True"
            )
            k = tuple(r[x] for x in summary.FIELDS)
            assert k not in records
            records[k] = r
    assert len(records) == 512
    return records


def study92(tag):
    ct, seg, _, _, split, sides, sources, _ = p.load_case(92)
    assert "right" in sides
    tissue = seg.copy()
    opp = tissue[:, :, split:]
    opp[opp != 0] = 4

    def counts(window, mask):
        return np.bincount(window[mask], minlength=5)

    refs = np.array([np.bincount(layer.ravel(), minlength=5) for layer in tissue])
    valid = np.flatnonzero(refs[:, 1:4].sum(axis=1))
    assert list(valid[-2:] + 1) == [75, 76]
    versions = ("baseline", "candidate2", tag)
    result = []
    for frac in (0.25, 0.5, 0.75):
        z = int(valid[round((len(valid) - 1) * frac)])
        masks = {}
        for v in versions:
            d = (
                (p.CACHE / "additions/masks")
                if v in ("baseline", "candidate2")
                else (p.CACHE / "masks")
            )
            path = d / ("" if v == "baseline" else v) / f"case_00092-right-{frac}.npz"
            masks[v] = p.read_packed(
                path, ct.shape, z, sources["imaging.nii.gz"], p.sha(p.OUT / (v + "_source.json"))
            )
        for mode in ("default", "all_optional"):
            if mode == "all_optional":
                for m, ii, vv in masks.values():
                    m[ii] = vv
            for k in (70, 71, *valid[-2:]):
                row = dict(
                    case="case_00092",
                    side="right",
                    fraction=frac,
                    seed_1based=z + 1,
                    mode=mode,
                    source_1based=int(k + 1),
                    reference_tp=int(refs[k, 1:4].sum()),
                    reference_tumor=int(refs[k, 2]),
                )
                actual = {}
                for name, (packed, _, _) in masks.items():
                    m = np.unpackbits(packed[k], axis=1, count=ct.shape[2]).view(bool)
                    actual[name] = m
                    c = counts(tissue[k], m)
                    row.update(
                        {
                            name + "_tp": int(c[1:4].sum()),
                            name + "_parenchyma": int(c[1]),
                            name + "_tumor": int(c[2]),
                            name + "_fp": int(c[0] + c[4]),
                            name + "_fn": int(refs[k, 1:4].sum() - c[1:4].sum()),
                        }
                    )
                for version in ("baseline", "candidate2"):
                    for label, mask in (
                        ("added", actual[tag] & ~actual[version]),
                        ("removed", actual[version] & ~actual[tag]),
                    ):
                        c = counts(tissue[k], mask)
                        prefix = "vs_" + version + "_" + label + "_"
                        row.update(
                            {
                                prefix + "tp": int(c[1:4].sum()),
                                prefix + "parenchyma": int(c[1]),
                                prefix + "tumor": int(c[2]),
                                prefix + "fp": int(c[0] + c[4]),
                            }
                        )
                result.append(row)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    tag = parser.parse_args().tag
    assert tag not in ("baseline", "candidate2", "candidate1") and tag.isidentifier()
    final = read_all(tag)
    folder = p.OUT / tag
    patients = []
    data = {
        "source_manifest_sha256": p.sha(p.OUT / (tag + "_source.json")),
        "patients": 44,
        "unique_starts": 256,
        "modes": 2,
        "comparators": {},
    }
    for comparator in ("baseline", "candidate2"):
        prior = read_all(comparator)
        after = (
            final
            if comparator == "baseline"
            else {
                k: {**r, **{c[4:]: val for c, val in r.items() if c.startswith("vs2_")}}
                for k, r in final.items()
            }
        )
        summary.evaluate(prior, after)
        reports = {}
        for mode in ("default", "all_optional"):
            group = [k for k in sorted(after) if k[-1] == mode]
            groups = {
                "all": group,
                "original38": [k for k in group if int(k[0][-5:]) in p.CASES],
                "disclosed6": [k for k in group if int(k[0][-5:]) in p.ADDITIONS],
                "midpoint": [k for k in group if k[2] == "0.5"],
            }
            reports[mode] = {
                name: summary.summary(keys, prior, after) for name, keys in groups.items()
            }
            assert len(group) == 256 and reports[mode]["all"]["opposite_assessable_starts"] == 253
            for case in sorted({k[0] for k in group}):
                keys = [k for k in group if k[0] == case]
                m = summary.summary(keys, prior, after)
                patients.append(
                    dict(
                        case=case,
                        comparator=comparator,
                        mode=mode,
                        **{k: v for k, v in m.items() if isinstance(v, int)},
                        changed_side_fraction=" ".join(
                            f"{k[1]}@{k[2]}" for k in keys if int(after[k]["changed_layers"])
                        ),
                    )
                )
        data["comparators"][comparator] = reports
    p.csv_file(folder / "paired_by_patient.csv", patients)
    table = study92(tag)
    p.csv_file(folder / "case00092_native_layers.csv", table)
    p.json_file(folder / "summary44.json", data)
    lines = [
        "# 已披露44例肾脏复测",
        "",
        "既有38人、220个起点，另加刚披露的6人、36个起点。对每个起点核对默认和全选待核层，两种用法各256对，逐体素比较。对照版本是提交 `452c3a1` 和候选二。",
        "",
        "|对照|模式|变动患者 / 44|变动起点 / 256|找回 / 丢失肿瘤|找回 / 丢失实质|新增 / 清除肾外误选|上越变多 / 变少起点|漏顶变多 / 变少起点|",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for c, label in (("baseline", "452c3a1"), ("candidate2", "候选二")):
        for mode, mode_name in (("default", "默认"), ("all_optional", "全选")):
            m = data["comparators"][c][mode]["all"]
            cells = [label, mode_name, m["changed_patients"], m["changed_starts"]]
            cells += [
                f"{m['added_' + name]} / {m['removed_' + name]}"
                for name in ("tumor", "parenchyma", "fp")
            ]
            cells += [
                f"{m[name + '_increased_starts']} / {m[name + '_decreased_starts']}"
                for name in ("superior_over_mm", "superior_miss_mm")
            ]
            lines.append("|" + "|".join(map(str, cells)) + "|")
    lines += [
        "",
        "不同起点会重复覆盖同一患者。全部起画层均逐体素保留。每种模式有253个起点具有对侧人工参考。",
        "",
        "## 00092 右肾上四分位起画",
        "",
        "起画位置是第70层，末两层为第75、76层。下表为默认模式，每格依次列出命中肿瘤和肾外误选体素数。",
        "",
        "|原生层|人工真瘤|452c3a1|候选二|本版|",
        "|---:|---:|---:|---:|---:|",
    ]
    for r in table:
        if r["fraction"] != 0.75 or r["mode"] != "default":
            continue
        cells = [
            r["source_1based"],
            r["reference_tumor"],
            *[f"{r[v + '_tumor']} / {r[v + '_fp']}" for v in ("baseline", "candidate2", tag)],
        ]
        lines.append("|" + "|".join(map(str, cells)) + "|")
    lines += [
        "",
        "[逐患者双基线比较](paired_by_patient.csv) · [00092 两种模式、三个起点的逐层得失](case00092_native_layers.csv) · [分队列及中段起画汇总](summary44.json)",
    ]
    lines += [
        "",
        "## 换起画层后的实际结果",
        "",
        "低、中、高分别在人工参考覆盖范围的25%、50%、75%处画一层。表内命中数的分母为目标肾最上方两层的全部人工肿瘤体素。全卷增删与历史基线 `452c3a1` 逐坐标比较。",
        "",
        "|右肾|起画|模式|末两层肿瘤命中 / 人工|末两层肾外误选|上越 / 漏顶 mm|全卷新增 / 丢失真组织|全卷新增 / 清除肾外误选|",
        "|---|---|---|---:|---:|---:|---:|---:|",
    ]
    evidence = ("upper2_tumor_tp", "upper2_tumor_ref", "upper2_fp", "superior_over_mm",
                "superior_miss_mm", "added_tp", "removed_tp", "added_fp", "removed_fp")
    for case in ("case_00056", "case_00058", "case_00070", "case_00092"):
        for fraction, label in (("0.25", "低"), ("0.5", "中"), ("0.75", "高")):
            k = (case, "right", fraction, "default")
            modes = [("默认", final[k]), ("全选", final[(*k[:3], "all_optional")])]
            if all(modes[0][1][field] == modes[1][1][field] for field in evidence):
                modes = [("两种", final[k])]
            for mode, r in modes:
                cells = [
                    case[-5:], label, mode,
                    f"{r['upper2_tumor_tp']} / {r['upper2_tumor_ref']}",
                    r["upper2_fp"], f"{r['superior_over_mm']} / {r['superior_miss_mm']}",
                    f"{r['added_tp']} / {r['removed_tp']}", f"{r['added_fp']} / {r['removed_fp']}",
                ]
                lines.append("|" + "|".join(map(str, cells)) + "|")
    lines += [
        "",
        "00092 右肾高起画仍上越 "
        + final["case_00092", "right", "0.75", "default"]["superior_over_mm"]
        + " mm。00070 右肾低、高起画的上端遗漏分别为 "
        + "、".join(final["case_00070", "right", f, "default"]["superior_miss_mm"]
                    for f in ("0.25", "0.75"))
        + " mm。00056 右肾低起画相对原基线全卷新增肾外体素 "
        + final["case_00056", "right", "0.25", "default"]["added_fp"] + " 个。",
        "",
        "[双对照的逐层新增、误删和肾外得失](changed_native_layers.csv) · [6个重点肾的3种起画位置与两种模式](target_seeds_paired.csv)。",
    ]
    (folder / "REPORT44_CN.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
