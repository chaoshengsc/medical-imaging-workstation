"""Prepare or reuse image-only, verified organ-model cache. Never opens a reference label."""
import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile,BadZipFile
import numpy as np
from experiments.real_reference_validation.holdout.audit_kidney import geometry


def matched(path,case,digest,shape,aff,graph,weight):
    with np.load(path,allow_pickle=False) as n:
        return (str(n["source_sha256"])==digest and str(n["case"])==case and not bool(n["used_fallback"])
            and str(n["axes"])=="LPS" and str(n["graph_sha256"])==graph and str(n["weights_sha256"])==weight
            and np.array_equal(n["affine"],aff) and n["labels"].shape==tuple(shape))


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("cache",type=Path);ap.add_argument("results",type=Path)
    a=ap.parse_args()
    graph="360b7b97765d1582ce0a83e1381e00228a63833647553149bbbd5a9ffb61809e"
    weight="0b96b9d1129129c3b0c3f4d761cdc26a3e52d607977c07336b893b88bfd312ce"
    manifest=a.cache/"kits23"/"selection.json"
    wanted={r["sha256"]:r["case"] for r in json.loads(manifest.read_text()) if r["file"]=="imaging.nii.gz"}
    found={};grid={c:geometry(a.cache/"kits23"/c/"imaging.nii.gz") for c in wanted.values()};inspected=0
    for f in Path("experiments/.seg3d_cache").rglob("*.npz"):
        try:
            with ZipFile(f) as z:
                if "source_sha256.npy" not in z.namelist():continue
            inspected+=1
            with np.load(f,allow_pickle=False) as source:
                digest=str(source["source_sha256"])
            case=wanted.get(digest)
            if case is not None and matched(f,case,digest,*grid[case],graph,weight):found[case]=f
        except (FileNotFoundError,BadZipFile):continue
    plans={c:("use_existing_source_bound_cache" if c in found else "first_compute") for c in wanted.values()}
    with (a.results/"cpu_prior_plan.json").open("x") as stream:
        json.dump({"plan":plans,"previous_bound_npz_checked":inspected},stream,indent=2)
    print(plans,flush=True)
    model="experiments/.seg3d_cache/real_reference_20261127/verified_workstation_model/organs.onnx"
    work=a.cache/"model_cache";work.mkdir(exist_ok=True)
    receipt=[]
    for checksum,c in wanted.items():
        output=work/(c+".npz");original=a.cache/"kits23"/c/"imaging.nii.gz"
        if c in found:
            if found[c]!=output:os.link(found[c],output)
        else:
            if output.exists():raise FileExistsError(output)
            subprocess.run([sys.executable,"-B","experiments/real_reference_validation/cache_renal_model.py",str(original),str(manifest),model,str(output)],check=True)
        assert matched(output,c,checksum,*grid[c],graph,weight)
        with np.load(output,allow_pickle=False) as n:
            receipt.append(dict(case=c,source_sha256=checksum,npz_sha256=hashlib.sha256(output.read_bytes()).hexdigest(),
                                source_shape_zyx=grid[c][0],runtime_seconds=float(n["runtime_ms"])/1000,matched_affine=True,
                                used_fallback=False,model_graph_sha256=graph,model_weights_sha256=weight))
    with (a.results/"fixed_model_cache.json").open("x") as stream:
        json.dump(receipt,stream,indent=2)


if __name__=="__main__":
    main()
