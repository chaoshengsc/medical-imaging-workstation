"""Check where the three official tumor delineations agree at the two known renal poles."""
import csv
import hashlib
import json
from pathlib import Path
import sys

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "experiments/real_reference_validation/holdout"))
from audit_kidney import geometry, read

CACHE = ROOT / "experiments/.seg3d_cache"
PREVIOUS = CACHE / "renal_mass_fat_refine_20261128/renal_final_from_00045"
NEW = CACHE / "renal56_58_fat_deep_20261128"
EVIDENCE = Path(__file__).resolve().parent
DECLARED = ROOT / "experiments/results/renal_mass_fat_refine_20261128/holdout/renal_final_from_00045/accepted_cold"
TREE = json.loads((PREVIOUS / "source_git_tree.json").read_text())
BLOBS = {r["path"]: r["sha"] for r in TREE["tree"]}
ANN = json.loads((PREVIOUS / "kidney_preflight.json").read_text())
TARGETS = json.loads((DECLARED / "independent_four_patient_summary.json").read_text())["cases"]


def verify_instance(path, case):
    body = path.read_bytes()
    upstream = f"dataset/{case}/instances/{path.name}"
    assert hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest() == BLOBS[upstream]


def compare(case):
    rec = next(r for r in ANN if r["case"] == case)
    folder = PREVIOUS / "kits23" / case
    shape, affine = geometry(folder / "imaging.nii.gz")
    ref_shape, ref_affine = geometry(folder / "segmentation.nii.gz")
    assert shape == ref_shape == tuple(rec["shape"])
    np.testing.assert_allclose(affine, ref_affine, rtol=0, atol=1e-5)
    split = rec["split"]
    whole = read(folder / "segmentation.nii.gz", shape, np.uint8)[:, :, :split]
    top = np.flatnonzero(whole.any(axis=(1, 2)))[-1]
    planes = np.array([top-1, top])
    majority = whole[planes] == 2
    low = np.zeros_like(majority)
    high = np.zeros_like(majority)
    per_instance_median = np.zeros_like(majority)
    directory = NEW / "reference_instances" / case
    instances = sorted({p.name.split("_annotation-")[0] for p in directory.glob("*.nii.gz")})
    for instance in instances:
        votes = np.zeros(majority.shape, np.uint8)
        for number in (1, 2, 3):
            path = directory / f"{instance}_annotation-{number}.nii.gz"
            verify_instance(path, case)
            contour_shape, contour_affine = geometry(path)
            assert shape == contour_shape
            np.testing.assert_allclose(affine, contour_affine, rtol=0, atol=1e-5)
            mask = read(path, shape, np.uint8)[planes, :, :split]
            assert np.isin(mask, [0, 1]).all()
            votes += mask
        low |= votes == 3
        high |= votes > 0
        per_instance_median |= votes >= 2
    for fraction, expected in zip((0.25, 0.5, 0.75), TARGETS[case]["per_25_50_75"], strict=True):
        with np.load(PREVIOUS / "renal_mask_scratch" / f"{case}-right-{fraction}-default.npz", allow_pickle=False) as data:
            prediction = np.unpackbits(data["packed"][planes], axis=-1, count=shape[-1])[:, :, :split].astype(bool)
        assert np.count_nonzero(prediction & majority) == expected["top2_tumor"]
        yield dict(case=case, side="right", start_percent=int(fraction*100), source_1based=list(map(int,planes+1)),
                   consensus_tumor=int(majority.sum()), unanimous_tumor=int(low.sum()), any_delineation=int(high.sum()),
                   disagreement=int((high & ~low).sum()), consensus_vs_per_instance_majority=int((majority ^ per_instance_median).sum()),
                   old_hit_consensus=int((prediction & majority).sum()), old_hit_unanimous=int((prediction & low).sum()),
                   old_fp_outside_all_delineations_and_whole_kidney=int((prediction & ~high & (whole[planes] == 0)).sum()))


if __name__ == "__main__":
    rows = list(compare("case_00056")) + list(compare("case_00058"))
    with (EVIDENCE / "original_tumor_reference_agreement.csv").open("x", newline="") as output:
        writer = csv.DictWriter(output, rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    for row in rows:
        print(row)
