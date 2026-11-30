"""Assert the exact renal package and observe the returned product branch metadata."""
from pathlib import Path
import sys
from frozen_import import verified_import, sha256

def load_renal(package, hashes):
    root=Path(package).resolve()
    key="workstation_ui/renal_terminal_branch.py"
    exists=key in hashes
    assert (root/key).is_file()==exists
    if exists: assert sha256(root/key)==hashes[key]
    tracking=verified_import(root,hashes,"renal")
    refinement=sys.modules["workstation_ui.renal_refinement"]
    branch=sys.modules.get("workstation_ui.renal_terminal_branch")
    if not exists:
        assert branch is None and not hasattr(refinement,"discover_renal_branch_planes")
    else:
        assert Path(branch.__file__).resolve()==root/key
        assert refinement.discover_renal_branch_planes is branch.discover_renal_branch_planes
    return tracking

def observe_evidence(tracking):
    """Forward unchanged input/output; copy only layer indices and diagnostic field counts."""
    evidence={}
    original=tracking.fuse_renal_arrays
    def audited(*args,**kwargs):
        output,info=original(*args,**kwargs)
        evidence.clear()
        for name in ("ct_branch_default_z0","ct_branch_optional_z0"):
            evidence[name]=tuple(int(n) for n in info.get(name,()))
        evidence["branch_probe_count"]=len(info.get("ct_branch_diagnostics",()))
        return output,info
    tracking.fuse_renal_arrays=audited
    return evidence
