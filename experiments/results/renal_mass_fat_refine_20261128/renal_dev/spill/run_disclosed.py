import csv
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
from verified_sources import load, mask, output


def checked(path, expected):
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError("frozen source mismatch")


def install(path):
    # Use the exact earlier experiment's package as the control for all other renal stages.
    repo = Path.cwd()
    signed = repo / "experiments/.seg3d_cache/renal_mass_fat_refine_20261128/renal_signed"
    release = json.loads((output / "renal_release.json").read_text())["packages"]["candidate"]
    for rel, h in release.items():
        checked(signed / rel, h)
    sys.path.insert(0, str(signed))
    import workstation_ui
    from workstation_ui import renal_tracking

    assert (
        Path(renal_tracking.__file__).resolve()
        == (signed / "workstation_ui/renal_tracking.py").resolve()
    )
    name = "workstation_ui.renal_refinement"
    spec = importlib.util.spec_from_file_location(name, path)
    candidate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(candidate)
    sys.modules[name] = candidate
    workstation_ui.renal_refinement = candidate
    return renal_tracking


def evaluate(case, track):
    info, a, ct, gt, model = load(case)
    rows = list(csv.DictReader((output / "renal_candidate.csv").open()))
    hist = list(csv.DictReader((output / "renal_candidate_layers.csv").open()))
    report = []
    for row in rows:
        if row["case"] != case or row["method"] != "candidate_default":
            continue
        side = row["side"]
        f = float(row["seed_fraction"])
        z = int(row["seed_1based"]) - 1
        own = slice(info["split"], None) if side == "left" else slice(None, info["split"])
        sem = np.zeros_like(gt)
        sem[:, :, own] = gt[:, :, own]
        ref = sem != 0
        loc = mask(case, side, f, ct.shape)
        source_rows = [
            r
            for r in hist
            if r["method"] == "candidate_default"
            and r["case"] == case
            and r["side"] == side
            and r["seed_fraction"] == row["seed_fraction"]
        ]
        for r in source_rows:
            i = int(r["source_1based"]) - 1
            assert np.sum(loc[i] & ref[i]) == int(r["tp"]) and np.sum(loc[i] & ~ref[i]) == int(
                r["fp"]
            )
        w = np.zeros_like(gt)
        w[z] = loc[z].astype("B") * 255
        proposal = track.propose_renal_with_reference(ct, w, z, affine=a, organ_labels=model)
        new = proposal.mask != 0
        opt = proposal.optional_cap_planes
        assert not np.any(new & ~loc)
        assert np.array_equal(new[z], w[z] != 0)
        ks = np.flatnonzero(ref.any(axis=(1, 2)))
        hi = int(ks[-1])
        m = new != loc
        idx = np.flatnonzero(m.any(axis=(1, 2)))
        end = int(np.flatnonzero(new.any(axis=(1, 2)))[-1])
        top = np.zeros_like(ref)
        top[hi - 1 : hi + 1] = True

        def stage(selected, roi, ref=ref, sem=sem):
            return {
                "tp": int(np.count_nonzero(selected & ref & roi)),
                "fp": int(np.count_nonzero(selected & ~ref & roi)),
                **{
                    name: int(np.count_nonzero(selected & (sem == t) & roi))
                    for t, name in [(1, "renal_tp"), (2, "tumor_tp"), (3, "cyst_tp")]
                },
            }

        def delta(roi, loc=loc, new=new, stage=stage):
            return {k: stage(loc, roi)[k] - v for k, v in stage(new, roi).items()}

        rec = {
            "case": case,
            "side": side,
            "seed_fraction": f,
            "seed_1based": z + 1,
            "prior_used_before": row["model_used"] == "True",
            "changed_planes_1based": (idx + 1).tolist(),
            "review_1based": [int(k + 1) for k, _ in opt],
            "old_full_dice": float(row["full_dice"]),
            "new_full_dice": float(2 * (new & ref).sum() / (new.sum() + ref.sum())),
            "reference_end_1based": int(hi + 1),
            "default_endpoint_error_mm": float((end - hi) * a[2, 2]),
            "upper_fp_before": int(loc[hi + 1 :].sum()),
            "upper_fp_after": int(new[hi + 1 :].sum()),
            "lost_full": delta(True),
            "old_top_two": stage(loc, top),
            "new_top_two": stage(new, top),
            "last_plane": {
                "gt": int(ref[hi].sum()),
                "old_tp": int((loc[hi] & ref[hi]).sum()),
                "new_tp": int((new[hi] & ref[hi]).sum()),
                "gt_tumor": int(np.count_nonzero(sem[hi] == 2)),
                "new_tumor_tp": int(np.count_nonzero(new[hi] & (sem[hi] == 2))),
            },
            "reference_top_tumor": int(np.count_nonzero(top & (sem == 2))),
            "new_voxels_added": int(np.count_nonzero(new & ~loc)),
        }
        more = new.copy()
        for q, plane in opt:
            assert not more[q].any() and not w[q].any()
            more[q] = plane != 0
        end_all = int(np.flatnonzero(more.any(axis=(1, 2)))[-1])
        rec["all_optional_endpoint_error_mm"] = float((end_all - hi) * a[2, 2])
        rec["all_optional_upper_fp"] = int(more[hi + 1 :].sum())
        rec["optional_planes"] = [
            {
                "source_1based": int(q + 1),
                "tp": int(((plane != 0) & ref[q]).sum()),
                "fp": int(((plane != 0) & ~ref[q]).sum()),
            }
            for q, plane in opt
        ]
        rec["full_reference_tumor"] = int((sem == 2).sum())
        rec["candidate_tumor_tp"] = int((new & (sem == 2)).sum())
        rec["candidate_renal_tp"] = int((new & (sem == 1)).sum())
        rec["candidate_cyst_tp"] = int((new & (sem == 3)).sum())
        print(
            case,
            side,
            f,
            rec["changed_planes_1based"],
            rec["lost_full"],
            rec["new_top_two"],
            rec["last_plane"],
            flush=True,
        )
        report.append(rec)
    return report


if __name__ == "__main__":
    track = install(Path(sys.argv[1]))
    result = []
    for case in ("case_00030", "case_00032", "case_00041", "case_00044"):
        result.extend(evaluate(case, track))
    dest = Path(sys.argv[2])
    if dest.exists():
        assert json.loads(dest.read_text()) == result
    else:
        dest.write_text(json.dumps(result, indent=2) + "\n")
