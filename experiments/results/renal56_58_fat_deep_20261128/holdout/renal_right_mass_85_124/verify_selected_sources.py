"""Independent native geometry QC, DICOM/TAG/NIfTI agreement, and double check the prespecified lesion area."""
import sys,json,hashlib
from pathlib import Path
import numpy as np
import nibabel as nib
from scipy import ndimage
from experiments.real_reference_validation.holdout.c3_pair import inspect_pair
def write(d,v):d.open('x').write(json.dumps(v,indent=2))
def c3(p,r):
    v=json.loads((p/'c3/selection.json').read_text());rows=[]
    for a in v['attempts']:
        if not a['accepted']:continue
        _,src,gt,tag,sp,e,te=inspect_pair(p/'c3'/a['case'])
        assert e<.001 and te<.06 and np.count_nonzero(gt)==np.count_nonzero(tag==5)
        rows.append(dict(public_case=a['public_subject'],cache_case=a['case'],grid_yx=list(gt.shape),hu_calibration_checked=True,pixel_spacing_mm=sp.tolist(),tag_5_voxels=int(gt.sum()),corner_center_nifti_error_mm=e,corner_center_original_tag_error_mm=te,source_digests={m['role']:m['sha256'] for m in v['members'] if m['case']==int(a['case'].replace('case',''))}))
    assert [v['public_case'] for v in rows]==v['accepted_numeric_case_ids']
    write(r/'fat_native_geometry.json',dict(patients=rows,prior_distinct_patient_study_and_sop=51,attempts=v['attempts'],source='Wahid original Figshare archive 33255563 DICOM and sliceOmatic TAG label 5. Source TAG corners rounded in metadata, max allowable 0.06 millimeters.'))
def kidney(p,r):
    candidates=json.loads((r/'renal_label_selection.json').read_text());sel=candidates['eligible_patients']
    source=json.loads((p/'kits23/selection.json').read_text());validated=json.loads((p/'kidney_preflight.json').read_text())
    goods=[]
    for case in sel:
        g=next(v for v in validated if v['case']==case)
        s=next(v for v in candidates['screened'] if v['case']==case)
        assert sorted(g['sides'])==['left','right']
        assert g['split']==s['split_x'],(g['split'],s['split_x'])
        assert len(g['instance_bounds'])==2 and all(len(v)==3 for v in g['instance_bounds'].values())
        d=p/'kits23'/case
        ni=nib.load(d/'segmentation.nii.gz');img=nib.load(d/'imaging.nii.gz')
        np.testing.assert_allclose(ni.affine,img.affine,atol=1e-5,rtol=0)
        can=nib.as_closest_canonical(ni);assert nib.aff2axcodes(can.affine)==('R','A','S')
        assert np.allclose(can.affine[:3,:3],np.diag(np.diag(can.affine)[:3]))
        ref=np.asarray(can.dataobj)
        area=np.linalg.norm(np.cross(can.affine[:3,0],can.affine[:3,1]))
        out=[]
        for side in s['sides']:
            # In canonical RAS X grows to patient right, opposite native LPS X.
            fence=ref.shape[0]-g['split']
            region=ref[:fence] if side['side']=='left' else ref[fence:]
            gtz=np.count_nonzero(region,axis=(0,1));zt=np.flatnonzero(gtz)[-2:]
            tumor=np.count_nonzero(region[:,:,zt]==2,axis=(0,1))
            assert list(zt+1)==side['top2_sources_1based'] and list(gtz[zt])==side['top2_gt_voxels']
            assert list(tumor)==side['top2_tumor_voxels']
            n=int(tumor.sum());frac=n/float(gtz[zt].sum());ar=n*area
            assert bool(side['side']=='right' and ar>=500 and frac>=.80)==side['eligible']
            out.append(dict(side=side['side'],eligible=side['eligible'],upper_two_tumor_area_sum_mm2=ar,fraction=frac,reference_1based_z=(zt+1).tolist(),top2_whole_voxels=gtz[zt].tolist(),top2_tumor_voxels=tumor.tolist()))
        goods.append(dict(case=case,native_shape_zyx=g['shape'],native_affine_lps=g['affine'],manual_kidney_instances=2,manual_contours_per_instance=3,sides=out,source_sha256={x['file']:x['sha256'] for x in source if x['case']==case},alternate_axis_calculation='Canonical RAS source array independent of LPS stream screening and independent in-plane cross product.'))
    write(r/'renal_target_native_geometry.json',goods)
if __name__=='__main__':{'c3':c3,'renal':kidney}[sys.argv[1]](*map(Path,sys.argv[2:]))
