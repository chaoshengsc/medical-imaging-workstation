"""Draw the two disclosed eccentric tumors using independently saved workstation masks."""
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


def draw(cache, output, index):
    records = {row["case"]: row for row in json.loads(index.read_text())}
    figures, axes = plt.subplots(2, 2, figsize=(8.4, 6.3), layout="constrained")
    font = FontProperties(fname="/System/Library/Fonts/Hiragino Sans GB.ttc")
    preflight = {row["case"]: row for row in json.loads((cache/"kidney_preflight.json").read_text())}
    colors = {"人工肿瘤边界":"#ffda70","本次补对":"#00b184","本次新增肾外像素":"#ee6845","仍漏的肿瘤":"#5992ef"}
    for row, (case, side, expected_hits, expected_fp) in enumerate([
        ("case_00032", "right", 94, 0), ("case_00044","left",198,51)
    ]):
        folder = cache/"kits23"/case
        record = records[case]
        assert record["affected_side"] == side
        archive = Path(record["storage"])
        assert archive.resolve().is_relative_to(cache.resolve())
        assert hashlib.sha256(archive.read_bytes()).hexdigest() == record["sha256"]
        with np.load(archive,allow_pickle=False) as data:
            z = int(data["source_1based"][0])-1
            current = data["default_native_uint8"][0] != 0
            shape, affine = scorer.data.geometry(folder/"imaging.nii.gz")
            assert hashlib.sha256((folder/"imaging.nii.gz").read_bytes()).hexdigest()==str(data["source_sha256"])
            np.testing.assert_allclose(affine, data["transformer_lps"],rtol=0,atol=1e-5)
            assert tuple(data["grid_shape_zyx"])==shape
        with np.load(cache/"renal_mask_scratch"/f"{case}-{side}-0.5-default.npz") as data:
            old=np.unpackbits(data["packed"][z],axis=1,count=shape[2]).astype(bool)
        ct=scorer.data.read(folder/"imaging.nii.gz",shape,nib.load(folder/"imaging.nii.gz").dataobj.dtype)[z]
        ref=scorer.data.read(folder/"segmentation.nii.gz",shape,np.uint8)[z]
        split=preflight[case]["split"]
        ref[:,slice(split,None) if side=="right" else slice(None,split)]=0
        tumor=ref==2
        gained=current & ~old
        spill=gained & (ref==0)
        assert np.count_nonzero(gained & tumor)==expected_hits and spill.sum()==expected_fp
        yy,xx=np.where(tumor|gained)
        low=np.array([yy.min(),xx.min()])
        high=np.array([yy.max(),xx.max()])
        center=(low+high)//2
        radius=max(30,int((high-low).max())//2+12)
        crop=tuple(slice(max(0,v-radius),min(n,v+radius+1)) for v,n in zip(center,shape[1:]))
        title=f'{case[-5:]} '+("右肾" if side=="right" else "左肾")+f' · 第 {z+1} 层'
        for col, ax in enumerate(axes[row]):
            ax.imshow(ct[crop],vmin=-100,vmax=125,cmap="gray",interpolation="nearest")
            ax.set_axis_off()
            if col==1:
                rgba=np.zeros((*tumor[crop].shape,4))
                for region,key in ((gained&(ref!=0),"本次补对"),(spill,"本次新增肾外像素"),(tumor&~current,"仍漏的肿瘤")):
                    rgba[region[crop]]=matplotlib.colors.to_rgba(colors[key],.78)
                ax.imshow(rgba,interpolation="nearest")
            ax.contour(tumor[crop],levels=[.5],colors=[colors["人工肿瘤边界"]],linewidths=.9)
            ax.set_title(title if col==0 else f'补回肿瘤 {expected_hits}/{int(tumor.sum())} · 新增肾外 {expected_fp}',fontproperties=font)
    axes[1,0].set_xlabel("")
    figures.suptitle("工作站默认结果与人工标注 · 从肾脏中段起画",fontproperties=font,fontsize=15)
    figures.legend(handles=[Patch(color=v,label=k) for k,v in colors.items()],loc="outside lower center",ncol=4,prop=font,frameon=False)
    if output.exists(): raise FileExistsError(output)
    figures.savefig(output,dpi=145)
    plt.close(figures)


if __name__=="__main__":
    draw(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]))
