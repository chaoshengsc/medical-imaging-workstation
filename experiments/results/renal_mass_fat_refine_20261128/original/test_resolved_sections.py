"""Report two independently generated synthetic renal sections and native-space edge cases."""
import json
import sys
from pathlib import Path
import numpy as np
from workstation_ui.renal_visible_section import resolved_superior_sections


def run():
    z,h,w=9,80,80
    yy,xx=np.ogrid[:h,:w]
    radius=np.hypot(yy-41,xx-38)
    working=np.zeros((z,h,w),np.uint8); working[2,radius<=15]=255
    old=working.copy();old[3,radius<=14]=255;old[4,radius<=5]=255
    local=old.copy();local[4,radius<=11]=255
    ct=np.full(working.shape,-85,np.float32);ct[1:4,radius<=15]=65;ct[4,radius<=11]=65
    labels=np.zeros_like(working);labels[2:4,radius<=13]=3
    affine=np.eye(4);affine[2,2]=4
    def score(image,manual=working,base=old,suggest=local,native=labels,grid=affine,seed=2,truth=radius<=11):
        a=base.copy();m=manual.copy()
        after=resolved_superior_sections(image,manual,base,suggest,native,seed,grid,3)
        np.testing.assert_array_equal(base,a);np.testing.assert_array_equal(manual,m)
        return [dict(slice_index=int(j),added_true=int(np.sum((planes!=0)&(base[j]==0)&truth)),
                     added_false=int(np.sum((planes!=0)&(base[j]==0)&~truth))) for j,planes in after]
    results={"resolved_section":score(ct)}
    persistent=ct.copy();persistent[5:7,radius<=11]=65
    results["persistent_bright_vessel"]=score(persistent)
    opposite=labels.copy();opposite[4,radius<=12]=2;results["contralateral_label"]=score(ct,native=opposite)
    cropped=tuple(a[:6] for a in (ct,working,old,local,labels));results["missing_distal_scan"]=score(*cropped)
    obstacle=working.copy();obstacle[5,40,39]=255;results["later_manual_slice"]=score(ct,manual=obstacle)
    reverse=affine.copy();reverse[2,2]=-4
    results["reversed_z"]=score(ct[::-1],working[::-1],old[::-1],local[::-1],labels[::-1],reverse,6)
    assert results["resolved_section"]==[dict(slice_index=4,added_true=276,added_false=0)]
    assert results["reversed_z"]==results["resolved_section"]
    assert all(not v for k,v in results.items() if k not in ("reversed_z","resolved_section"))
    return results


if __name__=="__main__":
    result=run()
    with Path(sys.argv[1]).open("x") as out:json.dump(result,out,indent=2)
