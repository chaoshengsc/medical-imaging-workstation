"""Sequentially inspect compressed public NIfTI headers without decoding any CT or reference voxels."""
import argparse
import hashlib
import json
import re
import subprocess
import zlib
from pathlib import Path
import nibabel as nib
import numpy as np

HF="65f1f295873a326230153c7e1de0c7dba10f0b29"
GH="c1088353084c17b8882a11db71429e7c022b7785"
DATA="neheller/KiTS-Challenge-Imaging"


def fetch_json(url):
    args=["curl","-fsSL","--retry","4","--max-time","45",url]
    return json.loads(subprocess.check_output(args))


def header_only(case):
    u=f"https://huggingface.co/datasets/{DATA}/resolve/{HF}/images/{case}.nii.gz?mui_nifti_header=4096"
    cmd=["curl","-fsSL","--retry","4","--retry-all-errors","--max-time","55","--max-filesize","4096","--range","0-4095","--write-out","%{http_code}",u]
    payload=subprocess.check_output(cmd)
    assert payload[-3:]==b"206" and len(payload)==4099
    block=zlib.decompressobj(16+zlib.MAX_WBITS).decompress(payload[:-3],348)
    assert len(block)==348
    h=nib.Nifti1Header(block)
    units=h.get_xyzt_units()[0]
    # The pinned author evaluator obtains numeric image spacing with SimpleITK and uses mm tolerances.
    # Preserve the missing header flag explicitly. Convert if an explicit alternative unit is given.
    mm_per_native={"mm":1.,"unknown":1.,"meter":1000.,"micron":.001}[units]
    aff=h.get_best_affine()
    orientations=nib.aff2axcodes(aff)
    zax,=tuple(i for i,d in enumerate(orientations) if d in ("I","S"))
    step=float(np.linalg.norm(aff[:3,zax]))
    assert abs(aff[2,zax]/step)>.99
    return dict(source_nifti_header_sha256=hashlib.sha256(block).hexdigest(),compressed_range_bytes=4096,
                uncompressed_bytes_used=348,axcodes=list(orientations),slice_pitch_mm=step*mm_per_native,header_spatial_unit=units,
                units_evidence="file unit" if units!="unknown" else "published KiTS evaluator consumes SimpleITK spacing directly in mm",
                native_shape=list(map(int,h.get_data_shape())),source_header_dtype=str(h.get_data_dtype()))


def main():
    ap=argparse.ArgumentParser();ap.add_argument("result",type=Path);opt=ap.parse_args()
    reg=json.loads((opt.result/"preregistration.json").read_text())
    entries=fetch_json(f"https://huggingface.co/api/datasets/{DATA}/tree/{HF}/images?limit=1000")
    by={x["path"]:x for x in entries}
    selected=[];attempts=[]
    for num in reg["order"]:
        c=f"case_{num:05d}";k=f"images/{c}.nii.gz"
        if k not in by:
            attempts.append(dict(case=c,accepted=False,reason="No public source CT in pinned HF revision"));continue
        info=header_only(c);row=dict(case=c,raw_CT_sha256=by[k]["lfs"]["oid"],**info)
        eligible=(3.75<=info["slice_pitch_mm"]<=5.)
        if not eligible:
            row.update(accepted=False,reason="Native slice pitch outside [3.75,5] mm")
        else:
            url=f"https://api.github.com/repos/neheller/kits23/contents/dataset/{c}"
            ms=fetch_json(url+"?ref="+GH)
            ins=fetch_json(url+"/instances?ref="+GH)
            seg=[f for f in ms if f["name"]=="segmentation.nii.gz" and f.get("size",0)>0]
            normals=[f for f in ins if re.fullmatch(r"kidney_instance-\d+_annotation-\d+\.nii\.gz",f["name"])]
            row.update(public_semantic_file_count=len(seg),public_manual_kidney_instance_files=len(normals))
            if len(seg)==1 and normals:
                row.update(accepted=True,reason="First eligible pitch with official semantic and manual instance references present");selected.append(c)
            else:row.update(accepted=False,reason="No matching public semantic file and manual instance set")
        attempts.append(row)
        print(c,info["slice_pitch_mm"],row["accepted"],flush=True)
        if len(selected)==reg["max_eligible"]:break
    with (opt.result/"selection.json").open("x") as f:
        json.dump(dict(cases=selected,attempts=attempts,no_voxel_data_used=True),f,indent=2)


if __name__=="__main__":main()
