"""Quantify every change and retained error by native HU without treating unannotated anatomy as reference."""
import csv,json
from pathlib import Path
import numpy as np
from experiments.real_reference_validation.holdout.c3_pair import inspect_pair
from experiments.results.real_reference_poles_deep_20261128.holdout.score_c3_deep import regions,compare
def main(cache,release,table):
    sign=json.loads(release.read_text());assert sign['old_case_retest_complete']
    sel=json.loads((cache/'c3/selection.json').read_text());rows=[]
    for ref in sel['attempts']:
        if not ref['accepted']:continue
        pid=ref['public_subject'];d=cache/'c3'/ref['case'];_,src,gt,tag,sp,e,te=inspect_pair(d)
        hu=src.volume[0];ds=src.datasets[0];valid=np.isfinite(hu)
        if hasattr(ds,'PixelPaddingValue'):
            low,high=sorted([int(ds.PixelPaddingValue),int(getattr(ds,'PixelPaddingRangeLimit',ds.PixelPaddingValue))])
            valid &= (ds.pixel_array<low)|(ds.pixel_array>high)
        bands={'invalid_or_stored_padding':~valid,'below_range':valid&(hu< -190),'in_range':valid&(hu>=-190)&(hu<=-30),'above_range':valid&(hu> -30)}
        assert np.all(sum(v.astype(np.int8) for v in bands.values())==1)
        areas=regions(hu,valid,sp); native={}
        for ver in ('baseline','candidate'):
            with np.load(Path(sign['prediction_dirs'][ver])/f'{pid}.npz',allow_pickle=False) as packed:
                np.testing.assert_array_equal(packed['source_affine'],src.affine)
                native[ver]={m:packed[m] for m in ('default','soft')}
        for label,area in [('whole',areas['all']),('deep',areas['deep'])]:
            for mode in ('default','soft'):
                old,new=native['baseline'][mode],native['candidate'][mode]
                summ=[]
                for band,sub in bands.items():
                    n=compare(gt,old,new,area&sub);rows.append(dict(public_subject=pid,mode=mode,region=label,hu=band,**n));summ.append(n)
                whole=compare(gt,old,new,area)
                assert all(sum(v[k] for v in summ)==n for k,n in whole.items())
    with table.open('x',newline='') as f:
        w=csv.DictWriter(f,rows[0]);w.writeheader();w.writerows(rows)
if __name__=='__main__':
    import sys
    main(*map(Path,sys.argv[1:]))
