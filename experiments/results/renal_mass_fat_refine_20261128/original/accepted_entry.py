"""Use the frozen copy of the workstation entry point for paired case scoring."""
import hashlib
import importlib
import json
from pathlib import Path
import workstation_ui
from workstation_ui.renal_tracking import propose_renal_with_reference

root = Path(workstation_ui.__file__).resolve().parent
signature = Path(__file__).with_name("accepted_source.json").read_bytes()
assert hashlib.sha256(signature).hexdigest() == "c082cff8fca72213ad194215552697c3499dabe0944586dd375eb7911b646317"
manifest = json.loads(signature)
for name, digest in manifest.items():
    module = workstation_ui if name == "__init__" else importlib.import_module(f"workstation_ui.{name}")
    path = Path(module.__file__).resolve()
    assert path.parent == root and hashlib.sha256(path.read_bytes()).hexdigest() == digest, name
