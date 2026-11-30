"""Independent, native-grid mirror and boundary checks for the integrated terminal branch."""
from pathlib import Path
import sys,json,hashlib
import numpy as np
from frozen_renal_import import load_renal
from frozen_import import sha256

def main():
    path,release,out=map(Path,sys.argv[1:])
    hashes=json.loads(release.read_text())["packages"]["candidate"]
    load_renal(path,hashes)
    from workstation_ui.renal_terminal_branch import discover_renal_branch_planes
    fields=[]
    sy,sx=1.,1.
    y,x=np.ogrid[:96,:96]
    big=(y-44)**2+(x-44)**2<=20**2
    shifting=(y-44)**2+(x-66)**2<=5**2
    target=(y-44)**2+(x-44)**2<=10**2
    for mode in ("four_planes","three_planes","two_planes","rival_cyst","unaltered_HU","prior_existing_annotation"):
        n={"three_planes":18,"two_planes":17}.get(mode,24)
        for side,kidney in (("right",2),("left",3)):
            for direct in (1,-1):
                label=np.zeros((n,96,96),np.uint8)
                label[4:13,big]=kidney
                label[13:15,shifting]=kidney
                fixed=np.where(label!=0,17,0).astype(np.uint8)
                manual=np.zeros_like(label)
                manual[8]=fixed[8]
                if mode=="rival_cyst":
                    label[15:18,target]=23 if kidney==2 else 24
                if mode=="prior_existing_annotation": manual[16,target]=17
                ct=np.full(label.shape,65,np.float32)
                if mode!="unaltered_HU":
                    ct[16,target]=93
                    if n>17:ct[17,target]=125
                z,e=8,14
                if direct==-1:
                    label,fixed,manual,ct=(np.ascontiguousarray(item[::-1]) for item in (label,fixed,manual,ct))
                    z,e=n-1-z,n-1-e
                manual_before=manual.copy(); fixed_before=fixed.copy()
                default,opt,diag=discover_renal_branch_planes(ct,manual,fixed,label,z,np.diag([sx,sy,5.,1.]),kidney,[{"direction":direct,"last_accepted_z0":e}])
                dest={"four_planes":default,"three_planes":opt}.get(mode,())
                expected=[e+direct,e+2*direct]
                assert [k for k,v in dest]==(expected if mode in {"four_planes","three_planes"} else [])
                if mode!="four_planes":assert not len(default)
                if mode!="three_planes":assert not len(opt)
                for _,m in dest: assert m.dtype==np.uint8 and set(np.unique(m))=={0,17}
                np.testing.assert_array_equal(manual,manual_before);np.testing.assert_array_equal(fixed,fixed_before)
                fields.append(dict(scenario=mode,side=side,toward=direct,native_z_count=n,default_1based=[k+1 for k,v in default],optional_1based=[k+1 for k,v in opt],manual_and_input_preserved=True))
    with out.open("x") as f:json.dump(dict(conditions=len(fields),fixed_tracking_hash=hashes["workstation_ui/renal_tracking.py"],results=fields),f,indent=2)
if __name__=="__main__":main()
