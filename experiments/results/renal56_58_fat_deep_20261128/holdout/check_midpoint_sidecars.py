"""Verify two native upper source-plane arrays captured in the same midpoint prediction."""
from pathlib import Path
import hashlib,json,csv,sys
import numpy as np
import nibabel as nib
def main(cache,results):
    freeze=hashlib.sha256((results/'renal_release.json').read_bytes()).hexdigest()
    storage=cache/'renal_midpoint_tip_masks'/freeze[:18]
    scores=[r for r in csv.DictReader((results/'renal_candidate.csv').open()) if r['method']=='candidate_default' and r['target_side']=='True' and float(r['seed_fraction'])==.5]
    locked=json.loads((results/'renal_label_selection.json').read_text())
    assert len(scores)==sum(sum(x['eligible'] for x in v['sides']) for v in locked['screened'] if v['accepted'])
    pre={v['case']:v for v in json.loads((cache/'kidney_preflight.json').read_text())};rows=[]
    sources={v['case']:v['sha256'] for v in json.loads((cache/'kits23/selection.json').read_text()) if v['file']=='imaging.nii.gz'}
    for r in scores:
        case,side=r['case'],r['side'];f=storage/(case+'_'+side+'.npz');g=pre[case]
        with np.load(f,allow_pickle=False) as n:
            assert str(n['case'])==case and str(n['side'])==side and str(n['source_sha256'])==sources[case] and str(n['freeze_sha256'])==freeze
            assert int(n['seed_1based'])==int(r['seed_1based'])
            np.testing.assert_array_equal(n['transformer_lps'],g['affine'])
            planes=n['default_native_uint8'];z=n['source_1based']
            assert planes.shape==(2,*g['shape'][1:]) and planes.dtype==np.uint8
            source=nib.as_closest_canonical(nib.load(cache/'kits23'/case/'segmentation.nii.gz'))
            want=got=fp=0
            for zz,mask in zip(z,planes,strict=True):
                # Canonical NIfTI plane is X(R) x Y(A); native workstation plane is Y(P) x X(L).
                ref=np.asarray(source.dataobj[:,:,int(zz)-1]).T[::-1,::-1]
                use=(slice(g['split'],None) if side=='left' else slice(None,g['split']))
                sel=mask[:,use]!=0;truth=ref[:,use]
                want+=int((truth==2).sum());got+=int(np.count_nonzero(sel&(truth==2)));fp+=int(np.count_nonzero(mask))-int(np.count_nonzero(sel&(truth!=0)))
            assert (want,got,fp)==tuple(int(r[name]) for name in ('last_two_tumor_ref','last_two_tumor_tp','upper_two_fp'))
            rows.append(dict(case=case,affected_side=side,source_1based=z.tolist(),seed_1based=int(r['seed_1based']),storage=str(f),sha256=hashlib.sha256(f.read_bytes()).hexdigest(),reference_tumor=want,covered_tumor=got,off_kidney_fp=fp))
    with (results/'recorded_midpoint_tip_masks.json').open('x') as stream:json.dump(rows,stream,indent=2)
if __name__=='__main__':main(*map(Path,sys.argv[1:]))
