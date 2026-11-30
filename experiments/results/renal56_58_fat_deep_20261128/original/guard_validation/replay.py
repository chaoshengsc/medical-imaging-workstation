"""Replay candidate 3 on synthetic fixtures, or on the 12 disclosed right-kidney starts."""
import argparse
import csv
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
from scipy import ndimage

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import paired_replay as paired


def load_guard(cases, enhancing=False):
    from unittest.mock import patch

    record = json.loads((HERE / "source.json").read_text())
    expected = record["final_enhancing_guard_sha256" if enhancing else "candidate_lobe_sha256"]
    package = Path("workstation_ui")
    options = [
        paired.ROOT / package,
        paired.CACHE / "packages/candidate3" / package,
        paired.CACHE.parent / "k56/regression92",
        paired.CACHE.parent / "k56/regression92/native_path",
    ]
    module_path = next((d / "renal_hypodense_lobe.py" for d in options
                        if (d / "renal_hypodense_lobe.py").is_file()
                        and paired.sha(d / "renal_hypodense_lobe.py") == expected), None)
    if module_path is None:
        raise RuntimeError(f"Missing frozen renal_hypodense_lobe.py with SHA-256 {expected}")
    spec = importlib.util.spec_from_file_location("verified_guard", module_path)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    if cases:
        tracking, _ = paired.load_product("candidate2")
    else:
        manifest = json.loads((HERE.parent / "candidate2_source.json").read_text())["files"]
        for filename, digest in manifest.items():
            if not filename.endswith("renal_hypodense_lobe.py"):
                if paired.sha(paired.ROOT / filename) != digest:
                    tracking, _ = paired.load_product("candidate2")
                    break
        else:
            from workstation_ui import renal_tracking as tracking
    from workstation_ui import renal_hypodense_lobe
    return guard, tracking, patch.object(renal_hypodense_lobe, "dark_renal_lobe", guard.dark_renal_lobe)


def hepatic_focus():
    """A hepatic lesion is separated by 5 mm from the manual kidney contour."""
    from workstation_ui.renal_refinement import fuse_renal_arrays

    y, x = np.ogrid[:116, :164]
    shape = (31, 116, 164)
    labels = np.zeros(shape, np.uint8)
    ct = np.full(shape, -80, np.float32)
    manual = np.zeros_like(labels)
    local = np.zeros_like(labels)
    lesion = np.zeros(shape, bool)
    kidney = (x - 82)**2 + (y - 75)**2 <= 15**2
    liver = (x >= 8) & (x < 96) & (y > 8) & (y < 99) & (ndimage.distance_transform_edt(~kidney) > 2)
    opposite = (x - 143)**2 + (y - 58)**2 < 9**2
    lobe = kidney | (((x - 94) / 23)**2 + ((y - 82) / 25)**2 <= 1)
    for k in range(len(ct)):
        labels[k, liver] = 5
        ct[k, liver] = 84
        labels[k, opposite] = 3
        ct[k, opposite] = 110
        if 2 <= k <= 21:
            labels[k, kidney] = 2
            ct[k, lobe] = 98
        radius = 20 * np.sqrt(max(0, 1 - ((k - 15) / 11)**2))
        lesion[k] = (x - 52)**2 + (y - 49)**2 < radius**2
        ct[k, lesion[k]] = 24
        if 5 <= k <= 23:
            local[k, lobe] = 21
        if 9 <= k <= 26:
            local[k, (x >= 48) & (x <= 80) & (abs(y - 60) <= 15)] = 21
    manual[8, lobe] = 21
    local[8] = manual[8]
    predicted, _ = fuse_renal_arrays(manual, local, 8, labels, np.diag([1., 1., 4., 1.]), volume=ct)
    distance = ndimage.distance_transform_edt(~lobe)
    return {
        "gap_mm": min(distance[mask].min() for mask in lesion if mask.any()),
        "manual_focus_overlap": int(((manual != 0) & lesion).sum()),
        "local_focus_overlap": int(((local != 0) & lesion).sum()),
        "default_focus_overlap": int(((predicted != 0) & lesion).sum()),
        "newly_added_focus": int(((predicted != 0) & (local == 0) & lesion).sum()),
    }


def controls(guard):
    ref = json.loads((HERE / "controls.json").read_text())
    assert hepatic_focus() == ref["independent_liver_focus"]
    for spacing, width, hu, transpose, expected in ref["native_bridges"]:
        y, x = np.indices((110, 128))
        y, x = y * spacing[0], x * spacing[1]
        kidney = (x < 28) & (x >= 10) & (y >= 18) & (y < 53)
        found = (x > 34) & (x < 59) & (y >= 20) & (y < 51)
        gap = (x >= 28) & (x <= 34)
        ct = np.full(y.shape, -98, np.float32)
        ct[kidney], ct[found] = 103, 30
        ct[gap & (abs(y - 35) < width / 2)] = hu
        arrays = [found, kidney, ct, gap]
        if transpose:
            arrays = [a.T for a in arrays]
            spacing = spacing[::-1]
        assert bool(guard._has_native_attachment(*arrays, 84, spacing)) == expected
    widths = {"mixed_200_with_stable_80": 8., "small_stable_90": 9.,
              "full_replacement": 0., "full_stable_200": 20.}
    for row in ref["continuous_tissue"]:
        dy, dx = row["geometry_mm"]
        y, x = np.indices((85, 90))
        roi = (x * dx >= 15) & (x * dx < 35) & (y * dy >= 20) & (y * dy < 30)
        fixture = row["fixture"]
        stable = roi & (x * dx < 15 + widths[fixture])
        removed = stable if fixture == "small_stable_90" else roi
        old = np.broadcast_to(removed, (5,) + removed.shape).copy()
        ct = np.full(old.shape, 84, np.float32)
        ct[0, removed], ct[1:, stable] = 30, 32
        change = [(3, np.zeros_like(removed, np.uint8))]
        allowed = guard._supported_removals(change, old, removed, 0, (slice(0, 5), slice(None), slice(None)),
                                            ct, np.ones_like(old), np.full(5, 84.), dy * dx)
        assert bool(allowed) == row["accepted"]
        np.testing.assert_allclose([removed.sum() * dy * dx, stable.sum() * dy * dx],
                                   [row["cut_mm2"], row["stable_mm2"]])
    print("Passed: 5 mm hepatic focus, 24 native bridges, 16 persistent-tissue checks.")


def delta(mask, other, truth):
    gained, lost = mask & ~other, ~mask & other
    return [int(np.array_equal(mask, other)), int((gained & (truth != 0)).sum()),
            int((lost & (truth != 0)).sum()), int((gained & (truth == 2)).sum()),
            int((lost & (truth == 2)).sum()), int((gained & (truth == 0)).sum()),
            int((lost & (truth == 0)).sum())]


def real_cases(tracking):
    with (HERE / "cases.csv").open() as handle:
        expected = list(csv.reader(handle))[1:]
    actual = []
    for n in (56, 58, 70, 92):
        ct, labels, model, affine, split, _, hashes, scorer = paired.load_case(n)
        tissue = labels.copy()
        tissue[:, :, split:] = 0
        levels = np.flatnonzero(tissue.any(axis=(1, 2)))
        tip = levels[-2:]
        for fraction in (.25, .5, .75):
            z = int(levels[round((len(levels) - 1) * fraction)])
            manual = scorer.seed_plane(tissue[:, :, :split] != 0, z, ct.shape, slice(None, split))
            result = tracking.propose_renal_with_reference(ct, manual, z, affine=affine, organ_labels=model)
            np.testing.assert_array_equal(result.mask[z], manual[z])
            mask = result.mask != 0
            truth = tissue[tip]
            metrics = [f"{n:05d}", fraction, z + 1, levels[-1] + 1,
                       np.flatnonzero(mask.any(axis=(1, 2)))[-1] + 1, (truth != 0).sum(), (truth == 2).sum(),
                       (mask[tip] & (truth != 0)).sum(), (mask[tip] & (truth == 2)).sum(),
                       (mask[tip] & (truth == 0)).sum(), (mask & (labels != 0) & (tissue == 0)).sum()]
            cache = paired.CACHE / ("additions/masks" if n in paired.ADDITIONS else "masks")
            for tag in ("baseline", "candidate2"):
                folder = cache if tag == "baseline" else cache / tag
                path = folder / f"case_{n:05d}-right-{fraction}.npz"
                packed, _, _ = paired.read_packed(path, ct.shape, z, hashes["imaging.nii.gz"],
                                                 paired.sha(HERE.parent / f"{tag}_source.json"))
                with np.load(path, allow_pickle=False) as item:
                    metadata = {"manual_source", "affine"}
                    if metadata.issubset(item.files):
                        assert str(item["manual_source"]) == hashes["segmentation.nii.gz"]
                        np.testing.assert_allclose(item["affine"], affine, rtol=0, atol=1e-5)
                    else:
                        # These first snapshot files store the NIfTI source hash (which covers
                        # its affine), source shape, seed index and product manifest only.
                        assert tag == "baseline" and n in (56, 58)
                        assert metadata.isdisjoint(item.files)
                    np.testing.assert_array_equal(packed[z], np.packbits(manual[z] != 0, axis=1))
                other = np.unpackbits(packed, axis=2, count=ct.shape[2]).astype(bool)
                metrics.extend(delta(mask, other, tissue))
            actual.append([str(item) for item in metrics])
    assert actual == expected
    print("Passed: 4 cases, 12 seeds, all CSV fields, native masks, source- and geometry-matched caches.")


def enhancing_controls(guard):
    source = HERE.parent / "independent_review/renal_bright_nodule.py"
    spec = importlib.util.spec_from_file_location("renal_bright_control", source)
    independent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(independent)
    expected = json.loads((source.parent / "bright_007670c1e7d7.json").read_text())
    assert independent.run(Path(guard.__file__)) == expected
    print("Passed: independent enhancing nodule, subthreshold area, interrupted path, noise and controls.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", action="store_true", help="also verify the 12 starts against local scan/mask caches")
    parser.add_argument("--enhancing", action="store_true", help="verify the final native-path enhancing-tissue guard")
    args = parser.parse_args()
    module, product, active_guard = load_guard(args.cases, args.enhancing)
    with active_guard:
        controls(module)
        if args.cases:
            real_cases(product)
        if args.enhancing:
            enhancing_controls(module)
