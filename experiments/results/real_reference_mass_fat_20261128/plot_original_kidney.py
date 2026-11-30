"""Create a local-only audit view of two public KiTS23 slices from the already verified source."""
import argparse
from pathlib import Path
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Patch
from matplotlib.lines import Line2D
import nibabel as nib
import numpy as np

from score_original_kidneys import scorer
from score_original_mass import evaluate


def plot(candidate, sha, output):
    rows, _ = evaluate(candidate, sha)
    cohort, prior = scorer.paths(12, "case_00012")
    folder = cohort / "kits23" / "case_00012"
    shape, affine = scorer.data.geometry(folder / "imaging.nii.gz")
    image = scorer.data.read(folder / "imaging.nii.gz", shape, nib.load(folder/"imaging.nii.gz").dataobj.dtype)
    gt = scorer.data.read(folder / "segmentation.nii.gz", shape, np.uint8)
    import json
    info = next(e for e in json.loads((cohort/"kidney_preflight.json").read_text()) if e["case"]=="case_00012")
    own = slice(info["split"], None)
    with np.load(prior, allow_pickle=False) as receipt:
        labels = receipt["labels"]
    occupied = np.flatnonzero((gt[:,:,own] != 0).any(axis=(1,2)))
    k = int(occupied[round((len(occupied)-1)*0.5)])
    seed = scorer.seed_plane(gt[:,:,own] != 0, k, shape, own)
    mod = scorer.load_verified(candidate,sha,"figure_product")
    mask = mod.propose_renal_with_reference(image,seed,k,affine=affine,organ_labels=labels).mask
    top = occupied[-1]
    true = (gt != 0)
    true[:,:,:info["split"]] = False
    ys, xs = np.where(np.logical_or(true[top-1:top+1],mask[top-1:top+1]).any(axis=0))
    pad_y = int(round(10/np.linalg.norm(affine[:3,1])))
    pad_x = int(round(10/np.linalg.norm(affine[:3,0])))
    crop = np.s_[max(0,ys.min()-pad_y):ys.max()+pad_y+1, max(0,xs.min()-pad_x):xs.max()+pad_x+1]
    fig, axes = plt.subplots(2,2,figsize=(6.8,6.5),layout="constrained")
    fig.suptitle("KiTS23 00012  |  Left kidney, superior end",fontsize=14)
    for j,t in enumerate([top-1,top]):
        hit = next(r for r in rows if r["seed_fraction"]==.5 and r["source_1based"]==t+1 and r["mode"]=="automatic")
        b, f = (mask[t][crop]!=0),true[t][crop]
        assert (int((b&f).sum()), int((b&~f).sum()), int((~b&f).sum()))==(hit["tp"],hit["fp"],hit["fn"])
        for ax in axes[j]:
            ax.imshow(image[t][crop], cmap="gray",vmin=-65,vmax=200,interpolation="nearest")
            ax.axis("off")
        ax=axes[j,0]
        ax.contour(f, levels=[.5],colors=["#f3cc52"],linewidths=1.35)
        ax.contour(b, levels=[.5],colors=["#34b8ca"],linewidths=1.05)
        ax.set_title(f"Source slice {t+1}",fontsize=11)
        color=np.zeros((*b.shape,4),float)
        for overlap,rgb in [(b&f,(.12,.6,.43)),(b&~f,(.78,.27,.17)),(~b&f,(.29,.43,.78))]:
            color[overlap]=[*rgb,.86]
        axes[j,1].imshow(color,interpolation="nearest")
        axes[j,1].set_title(f'Correct {hit["tp"]}   Extra {hit["fp"]}   Missed {hit["fn"]}',fontsize=10)
    axes[1,0].legend(handles=[Line2D([0],[0],color="#f3cc52",label="Manual"),Line2D([0],[0],color="#34b8ca",label="Automatic")],
                     loc="upper center",bbox_to_anchor=(.5,-.025),ncol=2,frameon=False,fontsize=9)
    axes[1,1].legend(handles=[Patch(color=c,label=l) for c,l in [("#20996e","Correct"),("#c7452b","Extra"),("#4a6ec7","Missed")]],
                     loc="upper center",bbox_to_anchor=(.5,-.025),ncol=3,frameon=False,fontsize=8,handlelength=.8,columnspacing=.8)
    if output.exists():
        raise FileExistsError(output)
    fig.savefig(output,dpi=170)
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate",type=Path)
    parser.add_argument("sha")
    parser.add_argument("output",type=Path)
    args=parser.parse_args()
    plot(args.candidate,args.sha,args.output)
