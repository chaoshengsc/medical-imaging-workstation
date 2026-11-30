"""Load the exact package in a fresh evaluation process before either product module is imported."""
from importlib import import_module
import hashlib
import sys
from pathlib import Path


def sha256(path):
    h=hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda:stream.read(1<<20),b""):
            h.update(block)
    return h.hexdigest()


def verified_import(package_root, hashes, modality):
    root=Path(package_root).resolve()
    if any(n=="workstation_ui" or n.startswith("workstation_ui.") for n in sys.modules):
        raise RuntimeError("Workstation code was loaded before the frozen package. Use separate processes.")
    sys.path.insert(0,str(root))
    relevant=(["__init__","renal_tracking","renal_refinement"] if modality=="renal"
              else ["__init__","object_bundle","object_masks"])
    for name in relevant:
        key="workstation_ui/"+name+".py"
        assert sha256(root/key)==hashes[key],key
        module=import_module("workstation_ui" if name=="__init__" else "workstation_ui."+name)
        assert Path(module.__file__).resolve()==root/key
    if modality=="renal":
        tracking=sys.modules["workstation_ui.renal_tracking"]
        refinement=sys.modules["workstation_ui.renal_refinement"]
        assert refinement._ct_spacing is tracking._ct_spacing
        return tracking
    return sys.modules["workstation_ui.object_masks"]
