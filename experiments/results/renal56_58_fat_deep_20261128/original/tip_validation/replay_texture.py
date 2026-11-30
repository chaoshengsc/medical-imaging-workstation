"""Replay the live terminal-texture review branch on predeclared, disclosed KiTS23 right kidneys."""
import argparse
import csv
import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def branch_masks(result, seed, z):
    default = np.packbits(result.mask != 0, axis=2)
    np.testing.assert_array_equal(result.mask[z], seed[z])
    optional = {}
    for k, plane in result.optional_cap_planes:
        assert k not in optional and not result.mask[k].any() and k != z
        assert plane.shape == result.mask.shape[1:] and plane.dtype == np.uint8
        assert plane.any() and np.all((plane == 0) | (plane == seed[z].max()))
        optional[k] = np.packbits(plane != 0, axis=1)
    return default, optional


def benchmark(number, output):
    assert number in (55, 56, 58, 69, 70, 92, 99)
    root = next(parent.parent for parent in Path(__file__).resolve().parents if parent.name == "experiments")
    prior = root / "experiments/results/renal56_58_fat_deep_20261128/original"
    sys.path[:0] = [str(prior), str(root)]
    import paired_replay as audit
    from workstation_ui import renal_tracking
    from workstation_ui import renal_terminal_texture

    module = Path(renal_terminal_texture.__file__).resolve()
    assert module == root / "workstation_ui/renal_terminal_texture.py"
    sources = ["renal_terminal_texture", "renal_refinement", "renal_tracking", "renal_hypodense_lobe",
               "renal_prior_switch", "renal_terminal_branch", "renal_visible_section", "renal_terminal_lobe"]
    inputs = {name: digest(module.with_name(name + ".py")) for name in sources}
    ct, seg, organ, affine, split, sides, checksums, scorer = audit.load_case(number)
    assert "right" in sides
    own = slice(None, split)
    opposite = slice(split, None)
    tissue = seg.copy()
    other = tissue[:, :, opposite]
    other[other != 0] = 4
    refs = np.array([np.bincount(layer.ravel(), minlength=5) for layer in tissue])
    levels = np.flatnonzero(refs[:, 1:4].sum(axis=1))
    tip = levels[-2:]
    ref_tissue = tissue[tip]
    width = ct.shape[2]
    output.mkdir(parents=True, exist_ok=True)
    receipt = {"case": number, "source": checksums, "native_shape_zyx": list(ct.shape),
               "native_spacing_xyz": np.diag(affine)[:3].tolist(), "source_modules": inputs,
               "binding": "paired_replay.load_case verified CT/manual affine and source hashes, and organ prior origin"}
    (output / f"case_{number:05d}_source.json").write_text(json.dumps(receipt, indent=2) + "\n")
    with (output / f"case_{number:05d}.csv").open("x", newline="") as stream:
        writer = None
        for f in (0.25, 0.5, 0.75):
            z = int(levels[round((len(levels) - 1) * f)])
            seed = scorer.seed_plane(seg[:, :, own] != 0, z, ct.shape, own)
            with patch.object(renal_terminal_texture, "terminal_texture_additions", return_value=()):
                off = renal_tracking.propose_renal_with_reference(ct, seed, z, affine=affine, organ_labels=organ)
                old_default, old_opts = branch_masks(off, seed, z)
                del off
            on = renal_tracking.propose_renal_with_reference(ct, seed, z, affine=affine, organ_labels=organ)
            new_default, new_opts = branch_masks(on, seed, z)
            np.testing.assert_array_equal(old_default, new_default)
            for k, plane in old_opts.items():
                np.testing.assert_array_equal(plane, new_opts[k])
            added = sorted(set(new_opts) - set(old_opts))
            choices = [("default", ()), ("all_optional", tuple(new_opts))]
            choices.extend((f"single_new_source_{k+1}", (k,)) for k in added)
            for mode, selected in choices:
                before = old_default.copy()
                after = new_default.copy()
                if mode == "all_optional":
                    for k, plane in old_opts.items():
                        before[k] = plane
                for k in selected:
                    after[k] = new_opts[k]
                delta = audit.compare(before, after, tissue, refs, width, z)
                actual_top = int(np.flatnonzero(after.any(axis=(1, 2)))[-1])
                result = np.unpackbits(after[tip], axis=2, count=width).astype(bool)
                row = dict(case=number, side="right", seed_fraction=f, seed_source_1based=z+1, mode=mode,
                           upper_error_mm=round(float((actual_top-tip[-1])*affine[2,2]), 3),
                           tumor_denominator=refs[tip,2].sum(),
                           tumor_covered_by_plane=" ".join(map(str, (result & (ref_tissue==2)).sum(axis=(1,2)))),
                           new_optional_sources=" ".join(str(k+1) for k in added),
                           gained_parenchyma=delta["added_parenchyma"], gained_tumor=delta["added_tumor"],
                           gained_fp=delta["added_fp"], gained_opposite=delta["added_opposite"],
                           lost_tp=delta["removed_tp"], default_identical=True, manual_identical=True)
                print(number, f, mode, row["tumor_covered_by_plane"], row["gained_fp"], flush=True)
                if writer is None:
                    writer = csv.DictWriter(stream, fieldnames=list(row))
                    writer.writeheader()
                writer.writerow(row)
                stream.flush()
    assert all(inputs[n] == digest(module.with_name(n + ".py")) for n in sources), "source changed during replay"


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("number", type=int)
    args.add_argument("output", type=Path)
    opts = args.parse_args()
    benchmark(opts.number, opts.output)
