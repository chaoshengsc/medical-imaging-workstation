"""Score local kidney fusion candidates on previously evaluated KiTS patients.

Pass cache paths and source/frozen modules explicitly. Only the evaluator constructs
the manual seed and scores the reference. Its candidate adapter sees CT, one seed
slice, the case-matched prior and the source affine.
"""

import argparse
import csv
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from holdout import audit_kidney
from kits23_single_slice import evaluate_case

from workstation_ui import renal_tracking


def load_module(path):
    name = "renal_eval_candidate"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def run(args):
    audit_kidney.root = args.cohort
    module = load_module(args.candidate)
    case_dir = args.cohort / "kits23" / args.case
    prior_preflight = args.cohort / "kidney_preflight.json"
    pre = None
    if prior_preflight.exists():
        pre = next(x for x in json.loads(prior_preflight.read_text()) if x["case"] == args.case)
    with np.load(args.prior, allow_pickle=False) as cached:
        labels = cached["labels"]
        affine = cached["affine"]
        source_sha = str(cached["source_sha256"]) if "source_sha256" in cached else None
        if source_sha is None and not (
            args.case == "case_00008" and args.prior.name == "kidney_reference_00008.npz"
        ):
            raise ValueError("Missing source provenance")
        if source_sha and (str(cached["case"]) != args.case or bool(cached["used_fallback"])):
            raise ValueError("Mismatched or fallback model output")
    assert labels.dtype == np.uint8
    if pre is not None:
        assert tuple(pre["shape"]) == labels.shape
        np.testing.assert_allclose(affine, pre["affine"], atol=1e-6, rtol=0)
    signal = []

    class Candidate:
        @staticmethod
        def propagate_renal_ct(source, working, z):
            if source_sha and source.source_binding["sha256"] != source_sha:
                raise ValueError("Source image digest mismatch")
            np.testing.assert_allclose(affine, source.affine, atol=1e-5, rtol=0)
            assert labels.shape == source.volume.shape
            if hasattr(module, "propose_renal_with_reference"):
                result = module.propose_renal_with_reference(
                    source.volume, working, z, affine=source.affine, organ_labels=labels
                )
                fused, detail = result.mask, {"used_prior": result.used_model}
            elif hasattr(module, "track_with_organ_reference"):
                fused, detail = module.track_with_organ_reference(source, working, z, labels)
            else:
                local = renal_tracking.propagate_renal_ct(source, working, z)
                fused, detail = module.fuse_renal_arrays(working, local, z, labels, source.affine)
            signal.append(detail)
            return fused

    rows = []
    if pre is None:
        manifest = json.loads((case_dir.parent / "public_files.json").read_text())
        (entry,) = (r for r in manifest if r["case"] == args.case and r["file"] == "imaging.nii.gz")

        def tracker(ct, working, z, source_affine):
            source = SimpleNamespace(
                volume=ct,
                affine=source_affine,
                source_binding={"sha256": entry["sha256"]},
                modality="CT",
                intensity_unit="HU",
                geometry=SimpleNamespace(hu_calibrated=True),
                geometry_binding={"shape": ct.shape},
            )
            output = Candidate.propagate_renal_ct(source, working, z)
            return output, {k: ("untraced", None) for k in (-1, 1)}

        rows, _ = evaluate_case(case_dir.parent, args.case, tracker=tracker)
    else:
        rows = [
            row
            for _, row in audit_kidney.evaluate(
                case_dir, pre, [("candidate", Candidate)], [0.5, 0.25, 0.75]
            )
        ]
    for row, detail in zip(rows, signal, strict=True):
        row["prior_status"] = detail.get("reason", str(detail.get("used_prior", "")))
    args.out.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", dir=args.out.parent) as tmp:
        writer = csv.DictWriter(tmp, rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
        tmp.flush()
        os.link(tmp.name, args.out)
    print(args.case, len(rows), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cohort", type=Path)
    parser.add_argument("case")
    for name in ("prior", "candidate", "out"):
        parser.add_argument(name, type=Path)
    run(parser.parse_args())
