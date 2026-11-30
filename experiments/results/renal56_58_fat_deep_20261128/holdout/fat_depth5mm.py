"""Prespecified supplemental depth check, measured in the native calibrated image plane."""
import csv,json,sys
from pathlib import Path
import numpy as np
from scipy import ndimage as ndi
from experiments.real_reference_validation.holdout.c3_pair import inspect_pair
from experiments.results.real_reference_poles_deep_20261128.holdout.score_c3_deep import regions,compare
def distance(hu,valid,spacing):
    cc,n=ndi.label(valid&(hu< -600))
    touched=np.unique(np.concatenate((cc[0],cc[-1],cc[:,0],cc[:,-1])))
    external=np.isin(cc,touched[touched!=0]);assert external.any(),"no valid measured edge-connected exterior air; supplemental metric undefined"
    return ndi.distance_transform_edt(~external,sampling=spacing)
def main(cache,release,results):
    sign=json.loads(release.read_text());assert sign['old_case_retest_complete']
    collection=json.loads((cache/'c3/selection.json').read_text());rows=[]
    for ref in collection['attempts']:
        if not ref['accepted']:continue
        pid=ref['public_subject'];d=cache/'c3'/ref['case'];_,src,gt,tag,sp,e,te=inspect_pair(d);ds=src.datasets[0];hu=src.volume[0]
        valid=np.isfinite(hu)
        if hasattr(ds,'PixelPaddingValue'):
            lo,hi=sorted([int(ds.PixelPaddingValue),int(getattr(ds,'PixelPaddingRangeLimit',ds.PixelPaddingValue))]);valid&=(ds.pixel_array<lo)|(ds.pixel_array>hi)
        deep=regions(hu,valid,sp)['deep'];dist=distance(hu,valid,sp)
        # Retain original deep as source denominator. Any prediction or TAG fat in invalid padding is shown separately.
        fields={'all_original_deep':deep,'deep_ge5mm_external':deep&valid&(dist>=5.),'deep_lt5mm_external':deep&valid&(dist<5.),'deep_padding_or_invalid':deep&~valid}
        native={}
        for ver in ('baseline','candidate'):
            with np.load(Path(sign['prediction_dirs'][ver])/f'{pid}.npz',allow_pickle=False) as a:
                np.testing.assert_array_equal(a['source_affine'],src.affine)
                native[ver]={name:a[name] for name in ('default','soft')}
        for mode in ('default','soft'):
            checks={}
            for key,mask in fields.items():
                n=compare(gt,native['baseline'][mode],native['candidate'][mode],mask)
                rows.append(dict(public_subject=pid,mode=mode,region=key,region_area_pixels=int(mask.sum()),native_spacing_y_mm=sp[0],native_spacing_x_mm=sp[1],**n));checks[key]=n
            for k,v in checks['all_original_deep'].items():assert v==sum(bits[k] for scope,bits in checks.items() if scope!='all_original_deep')
    with results.open('x',newline='') as f:
        w=csv.DictWriter(f,rows[0]);w.writeheader();w.writerows(rows)
if __name__=='__main__':main(*map(Path,sys.argv[1:]))
