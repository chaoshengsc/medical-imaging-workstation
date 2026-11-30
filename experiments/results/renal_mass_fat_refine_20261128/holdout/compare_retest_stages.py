"""Compare each source layer and the actual stored midpoint masks across retained signed packages."""
from pathlib import Path
import csv,hashlib,json,sys,numpy as np
def main(dirs,out):
    names=('renal_candidate.csv','renal_candidate_layers.csv','renal_changed_voxels.csv','renal_candidate_optional.csv','retest_each_origin_paired.csv')
    digest=lambda f:hashlib.sha256(f.read_bytes()).hexdigest()
    d={str(folder):{n:digest(folder/n) for n in names} for folder in dirs}
    baseline=dirs[0];base_rows=json.loads((baseline/'recorded_midpoint_tip_masks.json').read_text());current={}
    for folder in dirs[1:]:
        now=json.loads((folder/'recorded_midpoint_tip_masks.json').read_text());assert len(now)==len(base_rows)
        counts={}
        for a,b in zip(base_rows,now,strict=True):
            assert (a['case'],a['affected_side'],a['source_1based'])==(b['case'],b['affected_side'],b['source_1based'])
            with np.load(a['storage'],allow_pickle=False) as ac,np.load(b['storage'],allow_pickle=False) as bc:
                np.testing.assert_array_equal(ac['transformer_lps'],bc['transformer_lps'])
                counts[a['case']]=int(np.count_nonzero(ac['default_native_uint8']!=bc['default_native_uint8']))
        current[str(folder)]=dict(metrics_identical={n:d[str(folder)][n]==d[str(baseline)][n] for n in names},two_native_tip_planes_pixel_differences_per_case=counts)
    with out.open('x') as f:json.dump(dict(baseline=str(baseline),stage_file_sha256=d,comparisons=current),f,indent=2)
if __name__=='__main__':main([Path(p) for p in sys.argv[2:]],Path(sys.argv[1]))
