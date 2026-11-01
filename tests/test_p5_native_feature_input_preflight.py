"""Native byte/header/patient-space protocol tests, no encoder or fitting."""
import gzip
import itertools
import json
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import nibabel as nib
import numpy as np
import SimpleITK as sitk

from experiments import p5_native_feature_input_preflight as native


def fixture(root, image_affine=None, mask_affine=None, mask=None, units='mm', qcode=1, scode=1, qshift=0, duplicate=False,shape=(32,32,16)):
    patient=native.CASE;prefix=f'BraTS-MEN-RT-Train-v2/{patient}/{patient}'
    a=np.diag([-1.,-1.,1.,1.]) if image_affine is None else image_affine.copy()
    b=a.copy() if mask_affine is None else mask_affine.copy()
    image=np.arange(np.prod(shape),dtype=np.float32).reshape(shape)+1
    if mask is None:
        mask=np.zeros(shape,np.uint8);mask[8,8,4]=1
    contents={};entries=[]
    for role,values,aff,suffix in (('image',image,a,'t1c'),('reference',mask,b,'gtv')):
        im=nib.Nifti1Image(values,aff);im.header.set_xyzt_units(units)
        q=aff.copy();q[0,3]+=qshift
        im.set_qform(q,qcode);im.set_sform(aff,scode)
        im.header.extensions.append(nib.nifti1.Nifti1Extension(6,b'PROTOCOL_FIXTURE'))
        content=gzip.compress(im.to_bytes(),mtime=0);member=prefix+'_'+suffix+'.nii.gz';contents[member]=content
        entries.append({'role':role,'member':member,'archive':'fixture.zip','member_bytes':len(content),'member_sha256':native.sha(content)})
    target=root/'fixture.zip'
    with warnings.catch_warnings():
        warnings.simplefilter('ignore',UserWarning)
        with zipfile.ZipFile(target,'w') as z:
            for name,data in contents.items():z.writestr(name,data)
            if duplicate:z.writestr(next(iter(contents)),next(iter(contents.values())))
    record={'patient_id':patient,'raw_inputs':entries}
    archive={'path':target,'relative_path':'fixture.zip','bytes':target.stat().st_size,'sha256':native.file_sha(target)}
    return record,archive


def tokenizer(values,foreground,patch_size,remove_background):
    coords=np.array(list(itertools.product(*(range(n//p) for n,p in zip(values.shape,patch_size,strict=True)))),np.int64)
    full=np.stack([values[tuple(slice(int(c*p),int((c+1)*p)) for c,p in zip(row,patch_size,strict=True))].ravel() for row in coords])
    return full,coords,None


def fake_official(path):
    from neurovfm_lesion_feature_probe import physical_affine
    actual=sitk.ReadImage(str(path));values=sitk.GetArrayFromImage(actual).astype(np.float32)
    full,coords,_=tokenizer(values,np.ones_like(values),patch_size=(4,16,16),remove_background=False)
    wrapper=lambda a:SimpleNamespace(numpy=lambda:a)
    return {'img':wrapper(full),'coords':wrapper(coords)}, {'loaded':actual,'processed':actual,'affine':physical_affine(actual),
        'values':values,'foreground':np.ones_like(values),'view':0,'tokenizer':tokenizer}


class NativeInputPreflightTests(unittest.TestCase):
    def test_extended_negative_axis_pair_and_full_preparation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);r,a=fixture(root);work=root/'work';work.mkdir()
            out=native.prepare_pair(r,a,work,prepare=fake_official)
            self.assertEqual(out['spatial']['source_foreground_voxels'],1)
            self.assertEqual(out['spatial']['image']['extensions_count'],1)
            self.assertEqual(out['spatial']['foreground_centres_and_corners_per_image'],9)
            self.assertEqual(out['spatial']['foreground_oracle_max_error_mm'],0)
            self.assertTrue(out['recovery']['default_patch_values_bit_identical'])
            self.assertEqual(len(out['lesion_token_indices']),len(out['control_token_indices']))

    def test_anisotropic_pair_oracle_and_wrong_axis_geometry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);aff=np.diag([-1.,-2.,3.,1.]);r,a=fixture(root,image_affine=aff)
            work=root/'work';work.mkdir();c=native.capture_members(r,a,work)
            _,mask,affine,info=native.validate_pair(c)
            self.assertEqual(info['foreground_oracle_max_error_mm'],0)
            image=sitk.ReadImage(str(c['image']['private']));wrong=affine.copy();wrong[0,3]+=.002
            with self.assertRaisesRegex(native.NativeInputRejected,'geometry_mismatch'):
                native.compare_runtime_geometry(wrong,image,native.outside_corners(mask.shape[::-1]))

    def test_identity_role_hash_duplicate_and_bounds_guards(self):
        for mode in ('case','role','archive_sha','member_sha','duplicate','member_limit','plain_limit'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);r,a=fixture(root,duplicate=mode=='duplicate');work=root/'work';work.mkdir()
                if mode=='case':r['patient_id']='BraTS-MEN-RT-0003-1'
                elif mode=='role':r['raw_inputs'][0]['role']='reference'
                elif mode=='archive_sha':a['sha256']='a'*64
                elif mode=='member_sha':r['raw_inputs'][0]['member_sha256']='a'*64
                with patch.object(native,'MAX_MEMBER',8 if mode=='member_limit' else native.MAX_MEMBER), \
                     patch.object(native,'MAX_PLAIN',128 if mode=='plain_limit' else native.MAX_PLAIN),self.assertRaises(native.NativeInputRejected):
                    native.capture_members(r,a,work)

    def test_native_form_units_nonbinary_empty_and_world_grid(self):
        for mode in ('qmissing','smissing','qconflict','units','nan','binary','empty','shape','grid','shear'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);kwargs={}
                if mode=='qmissing':kwargs['qcode']=0
                elif mode=='smissing':kwargs['scode']=0
                elif mode=='qconflict':kwargs['qshift']=.002
                elif mode=='units':kwargs['units']='meter'
                elif mode in ('nan','binary','empty','shape'):
                    mask=np.zeros((32,32,16) if mode!='shape' else (32,31,16),np.float32)
                    if mode!='empty':mask[8,8,4]=np.nan if mode=='nan' else 2 if mode=='binary' else 1
                    kwargs['mask']=mask
                else:
                    aff=np.diag([-1.,-1.,1.,1.]);aff[0,3]=.002
                    if mode=='shear':aff[0,1]=.1
                    kwargs['mask_affine']=aff
                r,a=fixture(root,**kwargs);work=root/'work';work.mkdir();c=native.capture_members(r,a,work)
                with self.assertRaises(native.NativeInputRejected):native.validate_pair(c)

    def test_source_replacement_before_and_after_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);r,a=fixture(root);work=root/'work';work.mkdir();c=native.capture_members(r,a,work)
            a['path'].write_bytes(b'replaced')
            # Reads use captured private originals, never the replaced archive path.
            _,_,_,result=native.validate_pair(c);self.assertEqual(result['source_foreground_voxels'],1)
            other=root/'other';other.mkdir()
            with self.assertRaises(native.NativeInputRejected):native.capture_members(r,a,other)
            c['reference']['private'].write_bytes(c['image']['private'].read_bytes())
            with self.assertRaises(native.NativeInputRejected):native.validate_pair(c)

    def test_full_entry_support_default_budget_and_control_fail_closed(self):
        for mode in ('default_changed','support_missing','control_overlap','over_budget','crop'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);r,a=fixture(root,shape=(64,64,132) if mode=='over_budget' else (32,32,16));work=root/'work';work.mkdir()
                from experiments import neurovfm_lesion_feature_probe as probe
                def prepare(path,mode=mode):
                    batch,t=fake_official(path)
                    if mode=='default_changed':
                        value=batch['img'].numpy().copy();value[0,0]+=1;batch['img']=SimpleNamespace(numpy=lambda:value)
                    if mode=='crop':
                        t['affine']=t['affine'].copy();t['affine'][0,3]+=100
                    return batch,t
                # Imported module name is the script-level name used by this entry.
                import neurovfm_lesion_feature_probe as module
                if mode=='support_missing':
                    original=module.recover_token_selection
                    def omit(*args,original=original):
                        selected,report=original(*args)
                        target=np.flatnonzero(np.all(args[1]==args[-1][0],axis=1))[0]
                        return selected[selected!=target],report
                    ctx=patch.object(module,'recover_token_selection',side_effect=omit)
                elif mode=='control_overlap':
                    ctx=patch.object(module,'validate_groups',side_effect=lambda lesion,control:probe.validate_groups(lesion,lesion))
                elif mode=='over_budget':ctx=patch.object(module,'ORACLE_ERROR_MM',module.ORACLE_ERROR_MM)
                else:ctx=patch.object(module,'ORACLE_ERROR_MM',module.ORACLE_ERROR_MM)
                with ctx,self.assertRaises(ValueError):native.prepare_pair(r,a,work,prepare=prepare)

    def test_nonfinite_actual_oracle_geometry_or_points_refused(self):
        for value in (float('nan'),float('inf')):
            image=sitk.Image([2,3,4],sitk.sitkUInt8);image.SetOrigin((value,0.,0.))
            with self.subTest(value=value),self.assertRaisesRegex(native.NativeInputRejected,'runtime_geometry_nonfinite'):
                native.compare_runtime_geometry(np.eye(4),image,native.outside_corners((2,3,4)))
        image=sitk.Image([2,3,4],sitk.sitkUInt8)
        fake=SimpleNamespace(GetDimension=lambda:3,GetOrigin=image.GetOrigin,GetSpacing=image.GetSpacing,
            GetDirection=image.GetDirection,TransformContinuousIndexToPhysicalPoint=lambda p:(float('nan'),0,0))
        with self.assertRaisesRegex(native.NativeInputRejected,'nonfinite_point'):
            native.compare_runtime_geometry(np.eye(4),fake,[(0,0,0)])


    def test_monitor_failure_has_zero_model_and_no_input_io(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict(native.os.environ):
            output=Path(tmp)/'new-run'/'report.json'
            with patch('remind_mr_input_preflight.supervise',return_value={
                    'status':'STOP_MONITOR','child_launched':False,'cleanup_confirmed':True}), \
                 patch.object(native,'fixed_input') as read,patch.object(native,'official_prepare') as prepare:
                self.assertEqual(native.parent(output,Path('unused-input'),native.INPUT_SHA),1)
            read.assert_not_called();prepare.assert_not_called()
            r=json.loads(output.read_text());self.assertEqual(r['not_run_cases'],1)
            self.assertFalse(r['usable_for_training']);self.assertEqual(r['encoder_forwards'],0)


    def test_public_cli_child_success_and_failure_never_build_models(self):
        import torch
        for valid in (True,False):
            with self.subTest(valid=valid),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);r,a=fixture(root);work=root/'work';work.mkdir();(work/'permit').touch()
                if not valid:a['sha256']='a'*64
                r['raw_inputs'][0]['archive']=r['raw_inputs'][1]['archive']='fixture.zip'
                a['relative_path']='fixture.zip'
                # child assigns relative_path from the same approved row.
                argv=['probe','--case',native.CASE,'--inputs','fixture.json','--inputs-sha256',native.INPUT_SHA,'--preflight-only','--child-work',str(work)]
                with patch.object(native.sys,'argv',argv),patch.object(native,'fixed_input',return_value=(r,a)), \
                     patch.object(native,'official_prepare',side_effect=fake_official),patch.object(torch,'set_num_interop_threads'), \
                     patch.object(torch,'load') as weights,patch('neurovfm_cpu_encoder_probe._build_cpu_class') as encoder, \
                     patch('neurovfm_cpu_head_probe._load_official_head') as head:
                    native.main()
                weights.assert_not_called();encoder.assert_not_called();head.assert_not_called()
                result=json.loads((work/'result.json').read_text())
                self.assertEqual(result['spatial_input_preparation'],'PASS' if valid else 'NOT_RUN')
                self.assertEqual(result['medical_qualification'],'NOT_READY');self.assertFalse(result['usable_for_training'])
                self.assertEqual(result['encoder_forwards'],0);self.assertFalse((work/'forward-intent.json').exists())
        for args in (['--case','BraTS-MEN-RT-0003-1'],['--case',native.CASE,'--execute-model']):
            with patch.object(native.sys,'argv',['probe','--inputs','i','--inputs-sha256',native.INPUT_SHA,'--preflight-only',*args]), \
                 patch.object(native,'parent') as parent:
                with self.assertRaises((ValueError,SystemExit)):native.main()
                parent.assert_not_called()


if __name__=='__main__':unittest.main()
