"""Verified workstation entry point for the original-cohort evaluation. Run from the repository root."""
from hashlib import sha256
from importlib import import_module
from pathlib import Path
import sys

FROZEN = Path("experiments/.seg3d_cache/real_reference_mass_fat_20261128/renal_product_verified").resolve()
HASHES = {
    "__init__": "944c65fc5ad809354a552c6257f5320fececa9e9f60209a53f8072169b689f27",
    "renal_tracking": "f1458d1edebc0e3f88aef6fba1a7e6081c78da9a16c3ad1a25ee72b158f05043",
    "renal_refinement": "36c60b7fc57b44b941a449c559d14f47892b4f99f3a2b4ed1256a6a94cd0ccee",
    "renal_terminal_branch": "c2d6f52564ce2e778ea77838f579b6d0fcaf1355abc42e022bfb5e2a09985966",
}
if not FROZEN.is_dir():
    FROZEN = Path.cwd().resolve()
sys.path.insert(0, str(FROZEN))
for name, digest in HASHES.items():
    path = FROZEN / "workstation_ui" / (name + ".py")
    assert sha256(path.read_bytes()).hexdigest() == digest, name
    module = import_module("workstation_ui" if name == "__init__" else "workstation_ui." + name)
    assert Path(module.__file__).resolve() == path

from workstation_ui.renal_tracking import propose_renal_with_reference
