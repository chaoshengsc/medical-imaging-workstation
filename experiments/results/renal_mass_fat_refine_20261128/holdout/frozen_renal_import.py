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
    visible="workstation_ui/renal_visible_section.py"
    assert (root/visible).is_file()==(visible in hashes)
    if visible in hashes:assert sha256(root/visible)==hashes[visible]
    tracking=verified_import(root,hashes,"renal")
    refinement=sys.modules["workstation_ui.renal_refinement"]
    branch=sys.modules.get("workstation_ui.renal_terminal_branch")
    if not exists:
        assert branch is None and not hasattr(refinement,"discover_renal_branch_planes")
    else:
        assert Path(branch.__file__).resolve()==root/key
        assert refinement.discover_renal_branch_planes is branch.discover_renal_branch_planes
    assert "workstation_ui.renal_visible_section" not in sys.modules
    return tracking

def observe_evidence(tracking):
    """Forward unchanged input/output; copy only layer indices and diagnostic field counts."""
    evidence={}
    root=Path(tracking.__file__).resolve().parent
    visible=root/"renal_visible_section.py"
    original=tracking.fuse_renal_arrays
    def audited(*args,**kwargs):
        output,info=original(*args,**kwargs)
        mod=sys.modules.get("workstation_ui.renal_visible_section")
        if visible.is_file() and info.get("used_prior"):
            assert mod is not None and Path(mod.__file__).resolve()==visible
            assert Path(mod.resolved_superior_sections.__code__.co_filename).resolve()==visible
            assert "ct_resolved_section_z0" in info
        elif not visible.is_file():assert mod is None and "ct_resolved_section_z0" not in info
        evidence.clear()
        for name in ("ct_branch_default_z0","ct_branch_optional_z0","ct_resolved_section_z0"):
            evidence[name]=tuple(int(n) for n in info.get(name,()))
        evidence["branch_probe_count"]=len(info.get("ct_branch_diagnostics",()))
        return output,info
    tracking.fuse_renal_arrays=audited
    return evidence
