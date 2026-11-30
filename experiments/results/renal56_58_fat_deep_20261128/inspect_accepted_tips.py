"""Overlay the released masks and check three tumor contours on the original two patients."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager
from matplotlib.patches import Patch
import nibabel as nib
import numpy as np

from check_original_tumor_references import ANN, EVIDENCE, NEW, PREVIOUS, geometry, read, verify_instance


def accepted_mask(case, fraction, tag, shape, affine, imagesha):
    folder = NEW / "original/masks"
    if tag != "baseline":
        folder = folder / tag
    path = folder / f"{case}-right-{fraction}.npz"
    expected = hashlib.sha256((EVIDENCE / "original" / (tag + "_source.json")).read_bytes()).hexdigest()
    with np.load(path, allow_pickle=False) as data:
        assert str(data["source"]) == imagesha and str(data["version"]) == expected
        assert tuple(data["shape"]) == shape
        if "affine" in data:
            np.testing.assert_allclose(data["affine"], affine, rtol=0, atol=1e-5)
        return data["default"]


def case_material(case):
    info = next(r for r in ANN if r["case"] == case)
    folder = PREVIOUS / "kits23" / case
    image = folder / "imaging.nii.gz"
    shape, affine = geometry(image)
    split = info["split"]
    assert tuple(info["shape"]) == shape
    np.testing.assert_allclose(info["affine"], affine, rtol=0, atol=1e-5)
    semantic = read(folder / "segmentation.nii.gz", shape, np.uint8)[:, :, :split]
    planes = np.flatnonzero(semantic.any(axis=(1, 2)))[-2:]
    reference = semantic[planes]
    ct = read(image, shape, nib.load(image).dataobj.dtype)[planes, :, :split]
    any_reader = np.zeros_like(reference, bool)
    all_readers = np.zeros_like(reference, bool)
    majority = np.zeros_like(reference, bool)
    instance_dir = NEW / "reference_instances" / case
    for stem in sorted({p.name.split("_annotation-")[0] for p in instance_dir.glob("*.nii.gz")}):
        votes = np.zeros_like(reference)
        for n in (1, 2, 3):
            p = instance_dir / f"{stem}_annotation-{n}.nii.gz"
            verify_instance(p, case)
            assert geometry(p)[0] == shape
            np.testing.assert_allclose(geometry(p)[1], affine, rtol=0, atol=1e-5)
            votes += read(p, shape, np.uint8)[planes, :, :split]
        any_reader |= votes > 0
        all_readers |= votes == 3
        majority |= votes >= 2
    np.testing.assert_array_equal(majority, reference == 2)
    return ct, reference, all_readers, any_reader, planes, shape, affine, hashlib.sha256(image.read_bytes()).hexdigest()


def draw(tag):
    font_manager.fontManager.addfont("/System/Library/Fonts/Hiragino Sans GB.ttc")
    plt.rcParams["font.family"] = font_manager.FontProperties(fname="/System/Library/Fonts/Hiragino Sans GB.ttc").get_name()
    fig, axes = plt.subplots(3, 2, figsize=(7.2, 8.4))
    fig.subplots_adjust(left=.02, right=.98, top=.94, bottom=.07, hspace=.24, wspace=.04)
    colors = [[.06,.69,.51],[1,.64,.12],[.86,.22,.23]]
    rows = []
    panel_rows = {("case_00056",.25):0, ("case_00056",.5):1, ("case_00058",.5):2}
    for case in ("case_00056", "case_00058"):
        ct,ref,all_readers,any_reader,planes,shape,aff,sha = case_material(case)
        for fraction in (.25,.5,.75):
            for column,source in enumerate(("baseline",tag)):
                packed = accepted_mask(case,fraction,source,shape,aff,sha)
                mask = np.unpackbits(packed[planes],axis=2,count=shape[2])[:,:,:ref.shape[2]].astype(bool)
                tumor = ref==2
                rows.append(dict(case=case,fraction=fraction,source=source,consensus_total=int(tumor.sum()),consensus_hit=int((mask&tumor).sum()),unanimous_total=int(all_readers.sum()),unanimous_hit=int((mask&all_readers).sum()),off_kidney=int((mask&(ref==0)).sum()),outside_every_reader_and_kidney=int((mask&~any_reader&(ref==0)).sum())))
                r = panel_rows.get((case,fraction))
                if r is None: continue
                k = int(np.argmax(tumor.sum(axis=(1,2))))
                cut = tumor[k]
                y,x = np.where(cut)
                cx,cy = (x.min()+x.max())//2,(y.min()+y.max())//2
                half = int(max(np.ptp(x),np.ptp(y))/2)+38
                box = np.s_[max(0,cy-half):cy+half+1,max(0,cx-half):cx+half+1]
                ax=axes[r,column]
                ax.imshow(ct[k][box],vmin=-80,vmax=160,cmap="gray")
                overlay=np.zeros((*ct[k][box].shape,4))
                for select,color in zip((mask[k]&cut,cut&~mask[k],mask[k]&(ref[k]==0)),colors,strict=True):
                    overlay[select[box]]=(*color,.68)
                ax.imshow(overlay)
                ax.contour(cut[box],levels=[.5],colors="white",linewidths=.55)
                label="修复前" if not column else "修复后"
                ax.set_title(f"{case[-5:]} · {fraction:.0%} 起画 · 原始第 {planes[k]+1} 层 · {label}",fontsize=9)
                ax.axis("off")
    fig.legend(handles=[Patch(color=c,label=t) for c,t in zip(colors,("命中肿瘤","漏画肿瘤","肾外多画"),strict=True)],loc="lower center",ncol=3,frameon=False)
    path=NEW / f"original_kidney_tips_{tag}.png"
    fig.savefig(path,dpi=155)
    plt.close(fig)
    with (EVIDENCE / f"tumor_readers_{tag}.csv").open("x",newline="") as out:
        writer=csv.DictWriter(out, rows[0],lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(path)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release")
    tag=parser.parse_args().release
    assert tag.isidentifier() and tag!="baseline"
    draw(tag)
