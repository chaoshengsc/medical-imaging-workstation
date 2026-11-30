"""Score the isolated, signed candidate from the actual workstation entry point."""
from pathlib import Path
import hashlib, importlib, json
from workstation_ui.renal_tracking import propose_renal_with_reference

for name, expected in json.loads(Path(__file__).with_name("renal_signed_source.json").read_text()).items():
    m=importlib.import_module("workstation_ui" if name=="__init__" else "workstation_ui."+name)
    assert hashlib.sha256(Path(m.__file__).read_bytes()).hexdigest()==expected, name
