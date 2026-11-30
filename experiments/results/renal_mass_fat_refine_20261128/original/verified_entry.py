"""Use the frozen copy of the workstation entry point for paired case scoring."""
import hashlib
import importlib
import json
from pathlib import Path
import workstation_ui
from workstation_ui.renal_tracking import propose_renal_with_reference

root = Path(workstation_ui.__file__).resolve().parent
manifest = json.loads(Path(__file__).with_name("verified_source.json").read_text())
for name, digest in manifest.items():
    module = workstation_ui if name == "__init__" else importlib.import_module(f"workstation_ui.{name}")
    path = Path(module.__file__).resolve()
    assert path.parent == root and hashlib.sha256(path.read_bytes()).hexdigest() == digest, name
