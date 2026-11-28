"""Local-only visual comparison for the disclosed public KiTS23 target in native axial coordinates."""
import json
import sys
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties
from matplotlib.patches import Patch
import nibabel as nib
import numpy as np
from score_disclosed_kidneys import paths,scorer

def draw(previous,end_file,output):
    case="case_00012";folder,cache=paths(12,case);folder=folder/"kits23"/case
    shape,aff=scorer.data.geometry(folder/"imaging.nii.gz")
    ct=scorer.data.read(folder/"imaging.nii.gz",shape,nib.load(folder/"imaging.nii.gz").dataobj.dtype)
    gt=scorer.data.read(folder/"segmentation.nii.gz",shape,np.uint8)
    with np.load(cache,allow_pickle=False) as f:labels=f["labels"]
    group=folder.parents[1];split=next(r for r in json.loads((group/"kidney_preflight.json").read_text()) if r["case"]==case)["split"]
    own=slice(split,None);truth=gt[:,:,own]!=0
    active=np.flatnonzero(truth.any(axis=(1,2)));seed_z=int(active[round((len(active)-1)*.5)])
    seed=scorer.seed_plane(truth,seed_z,shape,own)
    from workstation_ui.renal_tracking import propose_renal_with_reference
    mask=propose_renal_with_reference(ct,seed,seed_z,affine=aff,organ_labels=labels).mask
    top=int(active[-1]);dest=Path(end_file);layers=[top-1,top]
    if previous:
        np.savez_compressed(dest,layers=layers,prior=mask[layers]!=0)
        return
    with np.load(dest) as f:before=f["prior"];np.testing.assert_array_equal(f["layers"],layers)
    gt[:,:,:split]=0;g=gt[layers]!=0
    yy,xx=np.where(np.any(g|before|(mask[layers]!=0),axis=0))
    roi=np.s_[max(0,yy.min()-12):yy.max()+13,max(0,xx.min()-12):xx.max()+13]
    figure,axes=plt.subplots(2,3,figsize=(8.4,5.8),layout="constrained")
    font=FontProperties(fname="/System/Library/Fonts/Hiragino Sans GB.ttc")
    for i,k in enumerate(layers):
        for j,a in enumerate(axes[i]):
            a.imshow(ct[k][roi],vmin=-55,vmax=200,cmap="gray",interpolation="nearest")
            a.set_axis_off();t=g[i][roi]
            if j==0:
                a.contour(t,levels=[.5],colors=["#ffcf6b"],linewidths=1.25)
                a.set_title(f"第 {k+1} 层 · 人工标注",fontproperties=font)
            else:
                pm=(before[i] if j==1 else mask[k]!=0)[roi]
                colors=np.zeros((*t.shape,4))
                for q,rgb in ((pm&t,(.12,.62,.46)),(pm&~t,(.85,.31,.20)),(~pm&t,(.32,.48,.81))):colors[q]=[*rgb,.88]
                a.imshow(colors,interpolation="nearest")
                a.set_title(("修复前" if j==1 else "修复后")+f" · 多 {np.sum(pm&~t)} / 漏 {np.sum(~pm&t)}",fontproperties=font)
                assert (int(np.sum(pm&t)),int(np.sum(pm&~t)),int(np.sum(~pm&t)))==[[(511,103,193),(588,97,116)],[(371,98,49),(389,66,31)]][i][j-1]
    figlegs=[Patch(color=c,label=label) for c,label in (("#20996e","正确"),("#d94f33","多画"),("#527acb","漏画"))]
    axes[1,1].legend(handles=figlegs,loc="upper center",bbox_to_anchor=(.5,-.025),ncol=3,prop=font,frameon=False)
    figure.suptitle("00012 左肾末两层 · 同一人工种子的前后对照",fontproperties=font,fontsize=15)
    if Path(output).exists():raise FileExistsError(output)
    figure.savefig(output,dpi=155);plt.close(figure)

if __name__=="__main__":draw(sys.argv[1]=="baseline",sys.argv[2],sys.argv[3] if len(sys.argv)>3 else None)
