"""Compare C3 candidate masks with the frozen prior version on locked quantitative reference planes."""
import argparse
import csv
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np

from c3_pair import inspect_pair
from audit_c3 import metrics


def checked_load(path, expected, name):
    assert hashlib.sha256(path.read_bytes()).hexdigest() == expected
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache",type=Path)
    parser.add_argument("module",type=Path)
    parser.add_argument("sha256")
    parser.add_argument("output",type=Path)
    parser.add_argument("--function",default="fat_mask")
    parser.add_argument("--kwargs",default="{}")
    args = parser.parse_args()
    prior = checked_load(args.cache/"baseline_fat.py","a0d53d24d23919f112e7727c2b2841824a6f0300544900724363b694551848f6","frozen_c3_prior")
    frozen = checked_load(args.module,args.sha256,"frozen_c3_candidate")
    kwargs = json.loads(args.kwargs)
    scorer = getattr(frozen,args.function)
    old_rows = {int(r["public_subject"]):r for r in csv.DictReader((args.cache/"fat_old.csv").open())}
    cohort = json.loads((args.cache/"c3"/"selection.json").read_text())
    for f in cohort["members"]:
        file = args.cache/"c3"/f"case{f['case']:02d}"/f["role"]
        assert hashlib.sha256(file.read_bytes()).hexdigest()==f["sha256"]
    report = []
    for subject in cohort["attempts"]:
        if not subject["accepted"]:
            continue
        idx = subject["public_subject"]
        d = args.cache/"c3"/subject["case"]
        path, src, gt, tag, sp, error, tag_error = inspect_pair(d)
        assert error < .001 and tag_error < .06
        old = prior.fat_mask(src)[0] != 0
        fresh = scorer(src, **kwargs)[0] != 0
        assert old.shape == fresh.shape == gt.shape
        loss = old & ~fresh
        gain = fresh & ~old
        pre = metrics(gt,old,sp,src.volume[0],tag)
        post = metrics(gt,fresh,sp,src.volume[0],tag)
        for k,v in pre.items():
            assert np.isclose(float(old_rows[idx][k]),v,atol=1e-12,rtol=0)
        gained_ref = int(np.count_nonzero(gain & gt))
        lost_ref = int(np.count_nonzero(loss & gt))
        gained_other = int(np.count_nonzero(gain & ~gt))
        lost_other = int(np.count_nonzero(loss & ~gt))
        assert pre["tp"]+gained_ref-lost_ref==post["tp"] and pre["fp"]+gained_other-lost_other==post["fp"]
        report.append(dict(public_subject=idx,nifti_corner_error_mm=error,tag_corner_error_mm=tag_error,
            pixel_area_mm2=float(np.prod(sp)),**post,old_dice=pre["dice"],old_recall=pre["recall"],
            gained_reference=gained_ref,lost_reference=lost_ref,gained_nonreference=gained_other,
            lost_nonreference=lost_other,old_predicted_mask_sha256=hashlib.sha256(np.packbits(old).tobytes()).hexdigest(),
            new_predicted_mask_sha256=hashlib.sha256(np.packbits(fresh).tobytes()).hexdigest()))
    assert len(report)==5
    with args.output.open("x",newline="") as f:
        table = csv.DictWriter(f,report[0])
        table.writeheader();table.writerows(report)


if __name__ == "__main__":
    main()
