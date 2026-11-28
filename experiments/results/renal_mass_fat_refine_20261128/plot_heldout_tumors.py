"""Show the preselected four upper-pole mass cases on their acquired CT planes."""
import csv
import hashlib
import json
from pathlib import Path
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties
from matplotlib.patches import Patch
import nibabel as nib
import numpy as np
from score_disclosed_kidneys import scorer


def draw(cache, evidence, destination):
    masks = json.loads((evidence/"recorded_midpoint_tip_masks.json").read_text())
    with (evidence/"retest_affected_patient_midpoint.csv").open() as stream:
        metrics = {r["case"]:r for r in csv.DictReader(stream) if r["mode"]=="default"}
    preflight = {r["case"]:r for r in json.loads((cache/"kidney_preflight.json").read_text())}
    fig, axes = plt.subplots(2, 2, figsize=(8, 7.1), layout="constrained")
    font = FontProperties(fname="/System/Library/Fonts/Hiragino Sans GB.ttc")
    colors = {"选中肿瘤":"#12a97b", "漏画肿瘤":"#4a86e3", "肾外误选":"#f06542"}
    for ax,item in zip(axes.ravel(),sorted(masks,key=lambda m:m["case"]),strict=True):
        case=item["case"]
        side=item["affected_side"]
        f=Path(item["storage"])
        assert f.resolve().is_relative_to(cache.resolve()) and hashlib.sha256(f.read_bytes()).hexdigest()==item["sha256"]
        d=cache/"kits23"/case
        with np.load(f,allow_pickle=False) as pack:
            inds=pack["source_1based"]-1
            pred=pack["default_native_uint8"]!=0
            shape,aff=scorer.data.geometry(d/"imaging.nii.gz")
            np.testing.assert_allclose(aff,pack["transformer_lps"],atol=1e-5,rtol=0)
            assert shape==tuple(pack["grid_shape_zyx"])
            assert hashlib.sha256((d/"imaging.nii.gz").read_bytes()).hexdigest()==str(pack["source_sha256"])
        ref=scorer.data.read(d/"segmentation.nii.gz",shape,np.uint8)[inds]
        split=preflight[case]["split"]
        ref[:,:,slice(split,None) if side=="right" else slice(None,split)]=0
        t=ref==2
        hits=int(np.count_nonzero(t&pred))
        n=int(t.sum())
        fp=int(np.count_nonzero(pred&(ref==0)))
        r=metrics[case]
        assert (n,hits,fp)==tuple(int(r[k]) for k in ("new_last_two_tumor_ref","new_last_two_tumor_tp","new_upper_two_fp"))
        j=int(np.argmax(t.sum(axis=(1,2))))
        k=int(inds[j])
        ct=scorer.data.read(d/"imaging.nii.gz",shape,nib.load(d/"imaging.nii.gz").dataobj.dtype)[k]
        # Fixed anatomical crop from the manual ipsilateral section; all displayed totals use both full planes.
        yy,xx=np.where(ref[j]!=0)
        center=np.array([yy.min()+yy.max(),xx.min()+xx.max()])//2
        radius=max(35,(max(int(np.ptp(yy)),int(np.ptp(xx)))+1)//2+15)
        box=tuple(slice(max(0,v-radius),min(sz,v+radius+1)) for v,sz in zip(center,shape[1:]))
        ax.imshow(ct[box],vmin=-85,vmax=170,cmap="gray",interpolation="nearest")
        rgba=np.zeros((*ct[box].shape,4))
        for region,(label,color) in zip((t[j]&pred[j],t[j]&~pred[j],pred[j]&(ref[j]==0)),colors.items(),strict=True):
            rgba[region[box]]=matplotlib.colors.to_rgba(color,.72)
        ax.imshow(rgba,interpolation="nearest")
        ax.contour(t[j][box],levels=[.5],colors=["#ffdc71"],linewidths=.7)
        ax.set_title(f"{case[-5:]} · 第 {k+1} 层\n两层肿瘤命中 {hits:,}/{n:,} · 肾外 {fp:,}",fontproperties=font,fontsize=10)
        ax.set_axis_off()
    fig.suptitle("独立 4 例右肾 · 中段起画 · 新旧结果相同",fontproperties=font,fontsize=15)
    fig.legend(handles=[Patch(color="#ffdc71",label="人工肿瘤边界")]+[Patch(color=v,label=k) for k,v in colors.items()],
        loc="outside lower center",ncol=4,prop=font,frameon=False)
    if destination.exists(): raise FileExistsError(destination)
    fig.savefig(destination,dpi=140)
    plt.close(fig)


if __name__=="__main__":
    draw(*(Path(v) for v in sys.argv[1:]))
