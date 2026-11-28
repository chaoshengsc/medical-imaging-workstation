"""Cache a production CPU organ prediction for a verified, already downloaded KiTS scan.

Run with PYTHONPATH=. in the workstation's dicom_gui environment. The inputs are the
CT image, its published selection manifest, and the local, checksum-matched ONNX pair.
Human reference segmentations are never opened here. Use an ignored output directory.
"""

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path

import nibabel as nib
import numpy as np
from holdout.audit_kidney import geometry, read
from PySide6.QtCore import QCoreApplication

from ai_engine import INPLANE_AXES_DICOM, AutoAIEngineThread


def sha256(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def cache_model_case(image_path, manifest, model_path, destination):
    if destination.exists():
        raise FileExistsError(destination)
    case = image_path.parent.name
    (row,) = (
        row
        for row in json.loads(manifest.read_text())
        if row["case"] == case and row["file"] == image_path.name
    )
    if sha256(image_path) != row["sha256"]:
        raise ValueError("Image digest differs from the selection manifest")
    model_hashes = {}
    repo = Path(__file__).resolve().parents[2]
    for line in (repo / "models/CHECKSUMS.sha256").read_text().splitlines():
        if line.startswith("#") or not line.strip():
            continue
        checksum, relative = line.split()
        if relative not in ("models/organs.onnx", "models/organs.onnx.data"):
            continue
        file = model_path.parent / Path(relative).name
        if sha256(file) != checksum:
            raise ValueError(f"Incorrect model digest for {file.name}")
        model_hashes[file.name] = checksum
    if set(model_hashes) != {"organs.onnx", "organs.onnx.data"} or model_path.name != "organs.onnx":
        raise ValueError("Incomplete model provenance")
    shape, affine = geometry(image_path)
    volume = read(image_path, shape, nib.load(image_path).dataobj.dtype)
    spacing_zyx = tuple(np.linalg.norm(affine[:3, :3], axis=0)[::-1])
    app = QCoreApplication.instance() or QCoreApplication([])
    results = []
    engine = AutoAIEngineThread(
        volume,
        lambda labels, elapsed: results.append((labels, elapsed)),
        model_path=str(model_path.resolve()),
        spacing=spacing_zyx,
        inplane_axes=INPLANE_AXES_DICOM,
    )
    engine._run_body()
    app.processEvents()
    if engine.used_fallback or len(results) != 1:
        raise RuntimeError("The production ONNX engine did not return an organ segmentation")
    labels, elapsed = results[0]
    if labels.dtype != np.uint8 or labels.shape != shape:
        raise ValueError("Output is not aligned to the CT grid")
    destination.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".npz") as temporary:
        np.savez_compressed(
            temporary,
            labels=labels,
            affine=affine,
            case=case,
            source_sha256=row["sha256"],
            graph_sha256=model_hashes["organs.onnx"],
            weights_sha256=model_hashes["organs.onnx.data"],
            runtime_ms=elapsed,
            axes="LPS",
            used_fallback=False,
        )
        temporary.flush()
        os.link(temporary.name, destination)
    print(f"{case}: {shape}, {elapsed / 1000:.1f} s, {destination}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("image", "manifest", "model", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    cache_model_case(args.image, args.manifest, args.model, args.output)
