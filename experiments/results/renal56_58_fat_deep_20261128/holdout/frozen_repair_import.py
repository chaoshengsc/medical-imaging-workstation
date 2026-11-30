"""Verify all issued product module files. Observe the actual lazy calls along each fusion route."""
from pathlib import Path
import sys
from frozen_import import verified_import, sha256

FUNCTIONS={
    "_restrict_organ_takeover":"renal_refinement",
    "discover_renal_branch_planes":"renal_terminal_branch",
    "resolved_superior_sections":"renal_visible_section",
    "terminal_branch_additions":"renal_terminal_lobe",
    "dark_renal_lobe":"renal_hypodense_lobe",
    "retagged_mass_additions":"renal_prior_switch",
}
def validate_loaded(root,hashes):
    for name,mod in tuple(sys.modules.items()):
        if name!="workstation_ui" and not name.startswith("workstation_ui."): continue
        rel="workstation_ui/__init__.py" if name=="workstation_ui" else name.replace(".","/")+".py"
        assert rel in hashes and Path(mod.__file__).resolve()==root/rel,(rel,root,mod.__file__)
def load_renal(package,hashes):
    root=Path(package).resolve()
    for name,digest in hashes.items():
        assert name.startswith("workstation_ui/") and Path(name).suffix==".py"
        assert sha256(root/name)==digest,name
    for f in (root/"workstation_ui").glob("*.py"):
        assert str(f.relative_to(root)) in hashes,f
    tracking=verified_import(root,hashes,"renal")
    validate_loaded(root,hashes)
    return tracking
def observe_evidence(tracking):
    evidence={}
    original=tracking.fuse_renal_arrays
    root=Path(tracking.__file__).resolve().parents[1]
    # The caller has already verified every module in this package before first import.
    available={str(f.relative_to(root)) for f in (root/"workstation_ui").glob("*.py")}
    def audited(*args,**kwargs):
        evidence.clear();calls={}
        def note(frame,event,arg):
            if event!="call":return
            name=frame.f_code.co_name
            expected=FUNCTIONS.get(name)
            if not expected:return
            package="workstation_ui."+expected
            if frame.f_globals.get("__name__")!=package:return
            rel=package.replace(".","/")+".py"
            assert rel in available and Path(frame.f_code.co_filename).resolve()==root/rel
            calls[name]=calls.get(name,0)+1
        prev=sys.getprofile()
        try:
            sys.setprofile(note)
            out,info=original(*args,**kwargs)
        finally:sys.setprofile(prev)
        validate_loaded(root,available)
        for key in ("ct_branch_default_z0","ct_branch_optional_z0","ct_resolved_section_z0","ct_terminal_lobe_z0","ct_competing_organ_trim_z0","ct_retagged_mass_z0","ct_attached_low_density_lobe_z0"):
            evidence[key]=tuple(int(k) for k in info.get(key,()))
        evidence['branch_probe_count']=len(info.get("ct_branch_diagnostics",()))
        evidence['observed_calls']=calls
        evidence['fusion_reason']=str(info.get('reason',''))
        if "ct_resolved_section_z0" in info:assert calls.get("resolved_superior_sections")==1
        if "ct_terminal_lobe_z0" in info:assert calls.get("terminal_branch_additions")==1
        if "ct_retagged_mass_z0" in info:assert calls.get("retagged_mass_additions")==1
        if info.get("ct_attached_low_density_lobe_z0"):
            assert calls.get("dark_renal_lobe")==1 and not calls.get("_restrict_organ_takeover") and not calls.get("resolved_superior_sections")
        if info.get("ct_competing_organ_trim_z0"):
            assert calls.get("_restrict_organ_takeover")==1 and not calls.get("resolved_superior_sections") and not calls.get("terminal_branch_additions")
        return out,info
    tracking.fuse_renal_arrays=audited
    return evidence
