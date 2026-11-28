"""Paired one-seed whole-kidney evaluation against a source-bound frozen organ model cache."""
import argparse
import csv
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

import numpy as np


def sha256(path):
    with path.open("rb") as stream:
        checksum = hashlib.sha256()
        for block in iter(lambda: stream.read(1024*1024), b""):
            checksum.update(block)
        return checksum.hexdigest()


def write_new_csv(path, rows):
    with path.open("x", newline="") as stream:
        table = csv.DictWriter(stream, rows[0])
        table.writeheader()
        table.writerows(rows)


class SourceBoundProposal:
    def __init__(self, module, path, case, expected, geometry, graph, weights):
        self.module = module
        self.case = case
        self.expected = expected
        self.geometry = np.asarray(geometry["affine"])
        with np.load(path, allow_pickle=False) as archive:
            assert str(archive["axes"]) == "LPS" and not bool(archive["used_fallback"])
            assert str(archive["case"]) == case and str(archive["source_sha256"]) == expected
            assert str(archive["graph_sha256"]) == graph and str(archive["weights_sha256"]) == weights
            np.testing.assert_array_equal(archive["affine"], self.geometry)
            self.labels = archive["labels"]
            assert self.labels.dtype == np.uint8 and self.labels.shape == tuple(geometry["shape"])
        self.review = []

    def propagate_renal_ct(self, source, seed, z):
        assert source.source_binding == {"official_kits23_case": self.case, "sha256": self.expected}
        assert source.volume.shape == self.labels.shape == seed.shape and source.intensity_unit == "HU"
        np.testing.assert_array_equal(source.affine, self.geometry)
        proposal = self.module.propose_renal_with_reference(
            source.volume, seed, z, affine=source.affine, organ_labels=self.labels)
        seed_side_votes = np.bincount(self.labels[z][seed[z] != 0], minlength=4)
        self.review.append({"used_model": bool(proposal.used_model),
                            "model_right_label_on_seed": int(seed_side_votes[2]),
                            "model_left_label_on_seed": int(seed_side_votes[3]),
                            "added_slice_indices_1based": [int(k)+1 for k in proposal.added_slices],
                            "trimmed_slice_indices_1based": [int(k)+1 for k in proposal.trimmed_slices]})
        return proposal.mask


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("cache", type=Path)
    cli.add_argument("module", type=Path)
    cli.add_argument("frozen_sha256")
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    root = args.cache.resolve()
    os.environ["MUI_KITS_REFERENCE_CACHE"] = str(root)
    from experiments.real_reference_validation.holdout import audit_kidney as auditor
    assert sha256(args.module) == args.frozen_sha256
    spec = importlib.util.spec_from_file_location("frozen_model_proposal", args.module)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    source_rows = json.loads((root/"kits23"/"selection.json").read_text())
    geometry_records = json.loads((root/"kidney_preflight.json").read_text())
    weights = {row.split()[1]: row.split()[0] for row in Path("models/CHECKSUMS.sha256").read_text().splitlines()
               if row.strip() and not row.startswith("#")}
    scored, reviews = [], []
    output_reviews = args.output.with_name(args.output.stem+"_review.csv")
    if args.output.exists() or output_reviews.exists():
        raise FileExistsError("Refusing to mix with an earlier result")
    for geometry in geometry_records:
        case = geometry["case"]
        image_row, = (r for r in source_rows if r["case"] == case and r["file"] == "imaging.nii.gz")
        case_dir = root/"kits23"/case
        assert image_row["sha256"] == sha256(case_dir/"imaging.nii.gz")
        seg_row, = (r for r in source_rows if r["case"] == case and r["file"] == "segmentation.nii.gz")
        assert seg_row["sha256"] == sha256(case_dir/"segmentation.nii.gz")
        adapter = SourceBoundProposal(module, root/"model_cache"/(case+".npz"), case,
                                      image_row["sha256"], geometry, weights["models/organs.onnx"],
                                      weights["models/organs.onnx.data"])
        for _, row in auditor.evaluate(case_dir, geometry, [("candidate", adapter)], [.5,.25,.75]):
            scored.append(row)
            review = adapter.review.pop()
            reviews.append(dict(case=case,side=row["side"], seed_fraction=row["seed_fraction"], **review))
            print("scored",case,row["side"],row["seed_fraction"], flush=True)
    write_new_csv(args.output, scored)
    write_new_csv(output_reviews, reviews)


if __name__ == "__main__":
    main()
