"""Repeat the two published development-set audits on the current workstation code.

From the project root, set PYTHONPATH=. and pass the original cache and a new output
directory. Sources, selection and definitions are documented in the companion protocol.
"""

import argparse
import csv
import hashlib
import json
from pathlib import Path

import c3_fat
import kits23_single_slice
import numpy as np
from scipy import ndimage


def file_sha256(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(2**20), b""):
        digest.update(chunk)
    return digest.hexdigest()


def renal_prediction(ct, working, index, affine):
    from workstation_ui.renal_tracking import track_renal_seed

    prediction = track_renal_seed(ct, working, index, affine=affine)
    return prediction, {k: ("untraced", None) for k in (-1, 1)}


def exterior_metrics(hu, spacing, reference, candidate):
    components, _ = ndimage.label(hu > -500)
    largest = np.argmax(np.bincount(components.ravel())[1:]) + 1
    body = ndimage.binary_fill_holes(components == largest)
    outside = ndimage.distance_transform_edt(~body, sampling=spacing) > 3
    return {
        "fp_outside_3mm": int((candidate & ~reference & outside).sum()),
        "reference_outside_3mm": int((reference & outside).sum()),
    }


def write_table(path, rows):
    with path.open("x", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, rows[0])
        writer.writeheader()
        writer.writerows(rows)


def run(cache, out, task):
    out.mkdir(exist_ok=True, parents=True)
    if task == "kidney":
        root = cache / "kits23"
        for member in json.loads((root / "public_files.json").read_text()):
            with (root / member["case"] / member["file"]).open("rb") as src:
                assert file_sha256(src) == member["sha256"]
        renal = []
        for case in kits23_single_slice.CASES:
            rows, _ = kits23_single_slice.evaluate_case(root, case, tracker=renal_prediction)
            renal.extend(rows)
        write_table(out / "kidney_development.csv", renal)
    if task == "fat":
        root = cache / "fat_c3"
        members = json.loads((root / "selection.json").read_text())["selected"]
        assert {m["case"] for m in members} == set(range(1, 6))
        for member in members:
            with (root / f"case{member['case']:02d}" / member["role"]).open("rb") as src:
                assert file_sha256(src) == member["sha256"]
        rows = [
            c3_fat.evaluate(root / f"case{k:02d}", region_metrics=exterior_metrics)
            for k in range(1, 6)
        ]
        write_table(out / "fat_development.csv", rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=("kidney", "fat"))
    parser.add_argument("cache", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    run(args.cache, args.output, args.task)
