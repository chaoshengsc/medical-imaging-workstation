"""Check each of six original manual instance grids against the source and the prespecified empty LPS plane."""
from pathlib import Path
import json,sys
import numpy as np
from experiments.real_reference_validation.holdout.audit_kidney import geometry,dose
def main(p,r):
    v=json.loads((r/'renal_label_selection.json').read_text());result=[]
    for row in v['screened']:
        if not row['accepted']: continue
        d=p/'kits23'/row['case'];sh,af=geometry(d/'imaging.nii.gz')
        split=row['split_x'];groups={}
        for f in [d/'segmentation.nii.gz']+sorted(d.glob('kidney_instance*.nii.gz')):
            shape,aff=geometry(f)
            assert sh==shape;np.testing.assert_allclose(af,aff,atol=1e-5,rtol=0)
            xs,xx,zz,yy=dose(f,sh)
            if f.name=='segmentation.nii.gz':
                assert xs[split]==0 and xs[:split].sum()>0 and xs[split:].sum()>0
                x0,z0=xx,zz;freq=(xs[:split].sum()/xs.sum())
                continue
            groups.setdefault(f.name.split('_')[1],[]).append(dict(x=xx,y=yy,z=zz))
        assert len(groups)==2 and all(len(g)==3 for g in groups.values())
        spans=sorted((min(k['x'][0] for k in g),max(k['x'][1] for k in g)) for g in groups.values())
        assert spans[0][1]<split<spans[1][0],(spans,split)
        result.append(dict(case=d.name,shape=sh,affine=af.tolist(),semantic_x=x0,semantic_z=z0,instance_bounds=groups,split=split,sides=['right','left'],reference_right_fraction=float(freq),method='The preselected empty full-volume sagittal plane separates six official instance masks, three per side; independent of relative kidney size.'))
    (p/'kidney_preflight.json').open('x').write(json.dumps(result,indent=2))
if __name__=='__main__':main(*map(Path,sys.argv[1:]))
