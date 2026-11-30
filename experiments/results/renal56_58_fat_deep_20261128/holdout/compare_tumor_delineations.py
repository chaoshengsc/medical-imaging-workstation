"""Measure midpoint mask coverage of unanimous manual material separate from disputed edge pixels."""
from pathlib import Path
import json,csv,sys
from collections import defaultdict
import numpy as np
from check_reference_tumor_instances import native_two
def main(p,registered,out):
    copies=json.loads((registered/'tumor_instance_src.json').read_text())
    sides={v['case']:v for v in json.loads((p/'kidney_preflight.json').read_text())}
    sidecars=json.loads((out/'recorded_midpoint_tip_masks.json').read_text())
    rows=[]
    for a in sidecars:
        c,side=a['case'],a['affected_side'];g=sides[c];z=np.array(a['source_1based'])-1;shape=g['shape']
        own=slice(None,g['split']) if side=='right' else slice(g['split'],None)
        folder=p/'label_screen'/'dataset'/c/'instances'
        by_instance=defaultdict(list)
        for source in copies:
            if source['case']==c:by_instance[source['file'].split('_annotation-')[0]].append(folder/source['file'])
        raw=native_two(p/'kits23'/c/'segmentation.nii.gz',z,shape)[:,:,own]
        certain=np.zeros(raw.shape,bool);possible=np.zeros_like(certain);consensus=np.zeros_like(certain)
        for files in by_instance.values():
            assert len(files)==3
            votes=sum(native_two(f,z,shape)[:,:,own] for f in files)
            certain|=votes==3;consensus|=votes>=2;possible|=votes>=1
        assert np.array_equal(consensus,raw==2)
        with np.load(p/'renal_mask_scratch'/f'{c}-{side}-0.5-default.npz',allow_pickle=False) as ar:
            old=np.unpackbits(ar['packed'][z],axis=-1,count=shape[2]).astype(bool)
        with np.load(a['storage'],allow_pickle=False) as ar:new=ar['default_native_uint8']!=0
        for j,k in enumerate(z):
            for tag,mask in [('published_majority',consensus[j]),('all_three_agree',certain[j]),('any_delineation',possible[j]),('reader_disagreement',possible[j]&~certain[j])]:
                b=old[j,:,own];n=new[j,:,own]
                rows.append(dict(case=c,side=side,source_1based=int(k+1),stratum=tag,reference_voxels=int(mask.sum()),old_covered=int(np.count_nonzero(b&mask)),new_covered=int(np.count_nonzero(n&mask)),newly_covered=int(np.count_nonzero(n&~b&mask)),newly_lost=int(np.count_nonzero(b&~n&mask))))
    with (out/'midpoint_tumor_reference_sensitivity.csv').open('x',newline='') as f:
        w=csv.DictWriter(f,rows[0]);w.writeheader();w.writerows(rows)
if __name__=='__main__':main(*map(Path,sys.argv[1:]))
