"""Score a preselected C3 cohort with the frozen workstation implementation."""

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path

from audit_c3 import load, metrics
from c3_pair import inspect_pair


def process(input_module, out, round_number):
    cache = Path(os.environ.get("MUI_C3_REFERENCE_CACHE", Path(__file__).resolve().parent))
    root = cache / f"fat_round{round_number}"
    module = load(input_module)
    sel = json.loads((root / "selection.json").read_text())
    results = []
    for r in sel["members"]:
        if f"case{r['case']:02d}" not in sel["accepted"]:
            continue
        file = root / f"case{r['case']:02d}" / r["role"]
        assert hashlib.sha256(file.read_bytes()).hexdigest() == r["sha256"]
    for row in sel["attempts"]:
        if not row["accepted"]:
            continue
        path, src, gt, tag, sp, err, tag_err = inspect_pair(root / row["case"])
        assert err < 0.001 and tag_err < 0.06
        pred = module.fat_mask(src)[0]
        results.append(
            dict(
                case=path.name,
                public_subject=row["public_subject"],
                nifti_corner_error_mm=err,
                tag_corner_error_mm=tag_err,
                **metrics(gt, pred, sp, src.volume[0], tag),
            )
        )
    with out.open("x", newline="") as f:
        w = csv.DictWriter(f, results[0])
        w.writeheader()
        w.writerows(results)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("input_module", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--round", type=int, choices=(2, 3), required=True)
    options = cli.parse_args()
    process(options.input_module, options.output, options.round)
