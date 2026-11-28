"""Snapshot only the workstation modules used by the paired renal evaluation."""
import argparse
import ast
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]


def freeze(destination, manifest):
    source = ROOT / "workstation_ui"
    target = destination / "workstation_ui"
    if destination.exists() or manifest.exists():
        raise FileExistsError("Use a fresh package and manifest")
    pending = {"__init__", "renal_tracking", "object_masks"}
    contents = {}
    while pending:
        name = pending.pop()
        if name in contents:
            continue
        contents[name] = (source / f"{name}.py").read_bytes()
        tree = ast.parse(contents[name])
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("workstation_ui."):
                pending.add(node.module.removeprefix("workstation_ui."))
    target.mkdir(parents=True)
    digests = {}
    for name in sorted(contents):
        path = target / f"{name}.py"
        with path.open("xb") as stream:
            stream.write(contents[name])
        assert path.read_bytes() == (source / path.name).read_bytes()
        digests[name] = hashlib.sha256(contents[name]).hexdigest()
    with manifest.open("x") as stream:
        json.dump(digests, stream, indent=2)
        stream.write("\n")
    print(json.dumps(digests))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    freeze(args.destination, args.manifest)
