"""Explicit protocol fixtures for clinical target identity and conservative topology."""
import copy
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pydicom
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.sequence import Sequence
from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage
from test_remind_mr_grid_evidence import fixture

from experiments import p5_expert_target_input as target
from study_data import SeriesVolume


def source_fixture(oblique=True):
    originals,_=fixture();headers=[]
    angle=np.pi/6 if oblique else 0
    row=np.array([np.cos(angle),np.sin(angle),0.]);col=np.array([-np.sin(angle),np.cos(angle),0.])
    affine=np.eye(4);affine[:3,:3]=np.column_stack((row*.7,col*1.5,[0,0,2.]));affine[:3,3]=[10,20,30]
    for i in range(16):
        d=copy.deepcopy(originals[0]);d.PatientID='VS-SEG-004';d.SOPInstanceUID=f'1.2.4.{i+1}'
        d.ImageOrientationPatient=[*row,*col];d.ImagePositionPatient=(affine@np.array([0,0,i,1]))[:3].tolist()
        d.Rows=d.Columns=32;d.PixelSpacing=[1.5,.7];d.SliceThickness=d.SpacingBetweenSlices=2
        d.file_meta=FileMetaDataset();d.file_meta.TransferSyntaxUID=ExplicitVRLittleEndian
        d.file_meta.MediaStorageSOPClassUID=MRImageStorage;d.file_meta.MediaStorageSOPInstanceUID=d.SOPInstanceUID
        d.BitsAllocated=d.BitsStored=16;d.HighBit=15;d.PixelRepresentation=0;d.SamplesPerPixel=1
        d.PhotometricInterpretation='MONOCHROME2';d.RescaleSlope=1;d.RescaleIntercept=0
        d.PixelData=(np.arange(1024,dtype=np.uint16).reshape(32,32)+i).tobytes();headers.append(d)
    rt=Dataset();rt.PatientID='VS-SEG-004';rt.StudyInstanceUID='1.2.1';rt.SeriesInstanceUID='1.2.20';rt.SOPInstanceUID='1.2.21'
    roi=Dataset();roi.ROINumber=1;roi.ROIName='TV';roi.ReferencedFrameOfReferenceUID='1.2.3'
    rt.StructureSetROISequence=Sequence([roi])
    frame=Dataset();frame.FrameOfReferenceUID='1.2.3';study=Dataset();series=Dataset();series.SeriesInstanceUID='1.2.2'
    study.RTReferencedSeriesSequence=Sequence([series]);frame.RTReferencedStudySequence=Sequence([study])
    rt.ReferencedFrameOfReferenceSequence=Sequence([frame])
    group=Dataset();group.ReferencedROINumber=1;group.ContourSequence=Sequence([]);rt.ROIContourSequence=Sequence([group])
    add_contour(rt,headers,affine,[(2,3),(5,3),(5,5),(2,5)],3)
    witness=target.bind_headers(headers,rt,'VS-SEG-004','TV')
    witness.update(patient_id='VS-SEG-004',source_dataset='TCIA_Vestibular_Schwannoma_SEG',split='train',
                   reference_spec_version=target.RASTER)
    return SeriesVolume.from_datasets(headers),rt,witness,affine


def add_contour(rt,headers,affine,polygon,layer):
    c=Dataset();c.ContourGeometricType='CLOSED_PLANAR';c.NumberOfContourPoints=len(polygon)
    c.ContourData=np.concatenate([(affine@np.array([x,y,layer,1]))[:3] for x,y in polygon]).tolist()
    ref=Dataset();ref.ReferencedSOPInstanceUID=headers[layer].SOPInstanceUID;c.ContourImageSequence=Sequence([ref])
    rt.ROIContourSequence[0].ContourSequence.append(c)


def label(witness):
    return {'tier':target.TIER,'bindings':copy.deepcopy(witness),
        'evidence':{'paper':target.PAPER,'source_note_sha256':target.SOURCE_NOTE_SHA,'inputs_sha256':target.INPUT_SHA,
          'basis':'PUBLISHED_SINGLE_UNILATERAL_VS_COHORT_AND_CONSENSUS_TV_WITH_EXPLICIT_MR_OBJECT_LINKS'},
        'pathology_confirmed_for_region':False,'usable_for_training':False,'real_fit_allowed':False,'lesion_type_admission':False}


class ExpertTargetTests(unittest.TestCase):
    def test_oblique_integer_centres_boundary_and_multiple_disjoint_polygons(self):
        s,rt,w,a=source_fixture();mask,info=target.rasterize(s,rt,w)
        expected=np.zeros(s.volume.shape,np.uint8);expected[3,3:6,2:6]=1
        self.assertTrue(np.array_equal(mask,expected));self.assertEqual(info['reference_voxels'],12)
        add_contour(rt,s.datasets,a,[(8,8),(9,8),(9,9),(8,9)],3)
        w.update(contour_count=2,point_count=8)
        mask,info=target.rasterize(s,rt,w);expected[3,8:10,8:10]=1
        self.assertTrue(np.array_equal(mask,expected));self.assertEqual(info['contours'],2)
        self.assertLessEqual(info['max_referenced_plane_error_mm'],1e-12)

    def test_wrong_patient_frame_reference_plane_and_finite_guards(self):
        for mode in ('patient','frame','sop','plane','nan','out','count','missing'):
            s,rt,w,a=source_fixture();c=rt.ROIContourSequence[0].ContourSequence[0]
            if mode=='patient':rt.PatientID='VS-SEG-005'
            elif mode=='frame':rt.StructureSetROISequence[0].ReferencedFrameOfReferenceUID='1.2.999'
            elif mode=='sop':c.ContourImageSequence[0].ReferencedSOPInstanceUID=s.datasets[4].SOPInstanceUID
            elif mode=='plane':c.ContourData[2]+=0.01
            elif mode=='nan':c.ContourData[0]=float('nan')
            elif mode=='out':c.ContourData=list((a@np.array([-.6,3,3,1]))[:3])+list(c.ContourData[3:])
            elif mode=='count':c.NumberOfContourPoints=5
            else:rt.ROIContourSequence[0].ContourSequence=Sequence([])
            with self.subTest(mode=mode),self.assertRaises((ValueError,AttributeError)):target.rasterize(s,rt,w)

    def test_unsupported_xor_keyhole_selfcross_and_nested_hole_refused(self):
        for mode in ('xor','repeat','self_cross','nested','touching'):
            s,rt,w,a=source_fixture();c=rt.ROIContourSequence[0].ContourSequence[0]
            if mode=='xor':c.ContourGeometricType='CLOSEDPLANAR_XOR'
            elif mode=='repeat':c.ContourData=list(c.ContourData)+list(c.ContourData[:3]);c.NumberOfContourPoints=5;w['point_count']=5
            elif mode=='self_cross':
                rt.ROIContourSequence[0].ContourSequence=Sequence([])
                add_contour(rt,s.datasets,a,[(2,3),(5,5),(2,5),(5,3)],3)
            else:
                poly=[(3,3.5),(4,3.5),(4,4.5),(3,4.5)] if mode=='nested' else [(5,3),(7,3),(7,5),(5,5)]
                add_contour(rt,s.datasets,a,poly,3);w.update(contour_count=2,point_count=8)
            with self.subTest(mode=mode),self.assertRaises(target.TargetRejected):target.rasterize(s,rt,w)

    def test_clinical_tier_is_not_pathology_or_training(self):
        _,_,w,_=source_fixture();entry=label(w);result=target.qualify_label(entry,w)
        self.assertEqual(result['status'],'DEVELOPMENT_LABEL_COMPONENT_QUALIFIED')
        self.assertFalse(result['pathology_confirmed_for_region']);self.assertFalse(result['real_fit_allowed'])
        for mode in ('binding','paper','pathology','product','tier'):
            e=copy.deepcopy(entry)
            if mode=='binding':e['bindings']['source_header_geometry_sha256']='b'*64
            elif mode=='paper':e['evidence']['paper']='unverified'
            elif mode=='pathology':e['pathology_confirmed_for_region']=True
            elif mode=='product':e['lesion_type_admission']=True
            else:e['tier']='UNSUPPORTED'
            with self.subTest(mode=mode),self.assertRaises(target.TargetRejected):target.qualify_label(e,w)
        for tier in ('CASE_LEVEL_CLASS_ONLY','UNVERIFIED'):
            self.assertEqual(target.qualify_label({'tier':tier},w)['status'],'NOT_ADMITTED_REGION_LABEL')
        bad=copy.deepcopy(entry);bad['tier']='PATHOLOGY_LINKED_LESION'
        with self.assertRaises(target.TargetRejected):target.qualify_label(bad,w)

    def test_pathology_proof_format_and_all_quarantined_aliases(self):
        _,_,w,_=source_fixture();entry=label(w);entry['tier']='PATHOLOGY_LINKED_LESION'
        entry['pathology_confirmed_for_region']=True;entry['pathology_document_sha256']='a'*64
        proof={'bindings':w,'original_document_sha256':'a'*64,'scope':'PATHOLOGY_LINKED_LESION',
               'evidence_origin':'EXTERNALLY_REVIEWED_PATHOLOGY_DOCUMENT'}
        self.assertTrue(target.qualify_label(entry,w,pathology_proof=proof)['pathology_confirmed_for_region'])
        entry['pathology_document_sha256']='z'*64;proof['original_document_sha256']='z'*64
        with self.assertRaises(target.TargetRejected):target.qualify_label(entry,w,pathology_proof=proof)
        for patient,source in (('case_240','vs-seg'),('tcia-vs-seg::VS-SEG-240','vs-seg'),
                ('BraTS-MEN-RT-0299-1','BraTS2024_MEN_RT'),('brats2024_men_rt::BraTS-MEN-RT-0299-1','BraTS2024_MEN_RT')):
            binding=dict(w,patient_id=patient,source_dataset=source);e=label(binding);e['tier']='PATHOLOGY_LINKED_LESION';e['pathology_document_sha256']='a'*64
            p=dict(proof,bindings=binding,original_document_sha256='a'*64)
            with self.subTest(patient=patient),self.assertRaises(target.TargetRejected):target.qualify_label(e,binding,pathology_proof=p)

    def test_reference_file_roundtrip_and_binding_qualification_negatives(self):
        s,rt,w,_=source_fixture();mask,_=target.rasterize(s,rt,w)
        binding={'shape_zyx':list(mask.shape),'source':'a'*64,'reference_version':'b'*64}
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'reference.npz';receipt=target.save_reference(path,mask,binding)
            loaded,meta=target.load_reference(path,receipt['file_sha256'],binding)
            self.assertEqual(loaded.tobytes(),mask.tobytes());self.assertFalse(meta['usable_for_training'])
            with self.assertRaises(FileExistsError):target.save_reference(path,mask,binding)
            for expected in (dict(binding,source='c'*64),dict(binding,reference_version='c'*64)):
                with self.assertRaises(target.TargetRejected):target.load_reference(path,receipt['file_sha256'],expected)
            with np.load(path,allow_pickle=False) as z:metadata=json.loads(z['metadata_json'].tobytes())
            metadata['pathology_confirmed_for_region']=True
            with path.open('wb') as f:np.savez(f,mask=mask,metadata_json=np.frombuffer(json.dumps(metadata).encode(),np.uint8))
            with self.assertRaises(target.TargetRejected):target.load_reference(path,target.sha(path.read_bytes()),binding)

    def test_reference_snapshot_replacement_is_not_admitted(self):
        s,rt,w,_=source_fixture();mask,_=target.rasterize(s,rt,w);binding={'shape_zyx':list(mask.shape),'source':'a'*64}
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'r.npz';receipt=target.save_reference(path,mask,binding);original=path.read_bytes()
            changed=mask.copy();changed[0,0,0]=1;other=Path(tmp)/'o.npz';target.save_reference(other,changed,binding);replacement=other.read_bytes()
            real_open=Path.open;opens=[]
            class After(io.BytesIO):
                def read(self,size=-1):
                    raw=super().read(size);path.write_bytes(replacement);return raw
            def intercepted(p,*args,**kwargs):
                if p==path and args==('rb',):opens.append(p);return After(original)
                return real_open(p,*args,**kwargs)
            with patch.object(Path,'open',intercepted):loaded,_=target.load_reference(path,receipt['file_sha256'],binding)
            self.assertEqual(loaded.tobytes(),mask.tobytes());self.assertEqual(len(opens),1)
            with self.assertRaises(target.TargetRejected):target.load_reference(path,receipt['file_sha256'],binding)

    def test_actual_archive_header_entry_snapshots_and_bad_member_sha(self):
        from pydicom.uid import RTStructureSetStorage
        s,rt,w,_=source_fixture()
        rt.SOPClassUID=RTStructureSetStorage;rt.file_meta=FileMetaDataset()
        rt.file_meta.TransferSyntaxUID=ExplicitVRLittleEndian
        rt.file_meta.MediaStorageSOPClassUID=rt.SOPClassUID;rt.file_meta.MediaStorageSOPInstanceUID=rt.SOPInstanceUID
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);index={};items=[]
            for role,objects in (('MR',s.datasets),('RTSTRUCT',[rt])):
                path=root/(role+'.zip');members=[]
                with zipfile.ZipFile(path,'w') as z:
                    for i,obj in enumerate(objects):
                        stream=io.BytesIO();pydicom.dcmwrite(stream,obj,enforce_file_format=True);raw=stream.getvalue()
                        name=f'{i:04}.dcm';z.writestr(name,raw)
                        members.append({'member':name,'sha256':target.sha(raw),'bytes':len(raw)})
                index[path.name]={'path':path.name,'sha256':target.sha(path.read_bytes()),'bytes':path.stat().st_size}
                item={'archive':path.name,'role':role,'members':members}
                if role=='RTSTRUCT':item.update(selected_for_native_reference=True,selected_original_member=members[0])
                items.append(item)
            r={'patient_id':target.CASE,'split':'train','source_dataset':'TCIA_Vestibular_Schwannoma_SEG',
               'annotation_semantic':{'roi_name':'TV'},'raw_inputs':items}
            with patch.object(target,'ROOT',root),patch.object(Dataset,'pixel_array',new=property(lambda _:self.fail('pixel decode'))):
                actual,headers,_,_=target.header_witness(r,index)
            self.assertEqual(actual['source_header_geometry_sha256'],w['source_header_geometry_sha256'])
            self.assertEqual(len(headers),16)
            corrupted=copy.deepcopy(r);corrupted['raw_inputs'][0]['members'][0]['sha256']='a'*64
            with patch.object(target,'ROOT',root),self.assertRaisesRegex(target.TargetRejected,'member_digest'):
                target.header_witness(corrupted,index)
            source=root/'MR.zip';original=source.read_bytes();real_open=Path.open;opens=[]
            class After(io.BytesIO):
                def read(self,size=-1):
                    raw=super().read(size);source.write_bytes(b'replaced');return raw
            def intercepted(path,*args,**kwargs):
                if path==source and args==('rb',):opens.append(path);return After(original)
                return real_open(path,*args,**kwargs)
            with patch.object(target,'ROOT',root),patch.object(Path,'open',intercepted):
                actual,_,_,_=target.header_witness(r,index)
            self.assertEqual(actual['source_header_geometry_sha256'],w['source_header_geometry_sha256']);self.assertEqual(len(opens),1)
            with patch.object(target,'ROOT',root),self.assertRaisesRegex(target.TargetRejected,'external_file_sha'):
                target.header_witness(r,index)


    def child_protocol_run(self, root, mode):
        import torch
        s,rt,w,_=source_fixture();entry=label(w)
        images={}
        for i,d in enumerate(s.datasets):
            stream=io.BytesIO();pydicom.dcmwrite(stream,d,enforce_file_format=True);images[str(i)+'.dcm']=stream.getvalue()
        work=root/'work';work.mkdir();(work/'permit').touch()
        manifest={'records':[{'patient_id':target.CASE}]};registry={'schema':target.LABEL_SCHEMA,
            'scope':'DEVELOPER_LABEL_COMPONENT_NOT_TRAINING_OR_PRODUCT_APPROVAL','entries':{target.CASE:entry}}
        with patch.object(target,'source_inputs',return_value=(manifest,{})),patch.object(target,'json_pin',return_value=registry), \
             patch.object(target,'header_witness',return_value=(w,s.datasets,rt,images)), \
             patch.object(torch,'set_num_interop_threads'),patch.object(torch,'load') as weights, \
             patch('neurovfm_cpu_encoder_probe._build_cpu_class') as encoder, \
             patch('neurovfm_cpu_head_probe._load_official_head') as head:
            def failure(*args):raise target.TargetRejected('PROTOCOL_FIXTURE_PREPARATION_FAILURE')
            if mode=='prepare':ctx=patch.object(target,'prepare_tokens',side_effect=failure)
            elif mode=='source':ctx=patch('neurovfm_lesion_feature_probe.read_source_limited',side_effect=RuntimeError('untrusted detail'))
            elif mode=='write':ctx=patch.object(target,'save_reference',side_effect=OSError('not disclosed'))
            elif mode=='reload':ctx=patch.object(target,'load_reference',side_effect=target.TargetRejected('PROTOCOL_REFERENCE_RELOAD_FAILURE'))
            else:ctx=patch.object(target,'prepare_tokens',return_value={'scope':'PROTOCOL_FIXTURE_NO_MODEL'})
            with ctx:target.child(work,Path('inputs'),target.INPUT_SHA,Path('registry'),'a'*64)
            weights.assert_not_called();encoder.assert_not_called();head.assert_not_called()
        return work,json.loads((work/'result.json').read_text())

    def test_preparation_failure_preserves_real_reference_and_prior_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            work,r=self.child_protocol_run(Path(tmp),'prepare')
            self.assertEqual(r['failure_stage'],'OFFICIAL_INPUT_PREPARATION')
            self.assertEqual(r['label_qualification']['status'],'DEVELOPMENT_LABEL_COMPONENT_QUALIFIED')
            self.assertEqual(r['source_grid'],'PASS');self.assertEqual(r['reference_generation'],'PASS')
            self.assertEqual(r['reference_save'],'PASS');self.assertEqual(r['preparation'],'FAILED')
            self.assertTrue(r['reference_artifact']['safe_roundtrip']);self.assertTrue((work/'source-grid-reference.npz').is_file())
            self.assertEqual(r['encoder_forwards'],0);self.assertFalse(r['real_fit_allowed'])

    def test_write_reload_and_product_reader_failures_have_truthful_stages(self):
        for mode,stage in (('source','SOURCE_PIXEL_READER'),('write','REFERENCE_SAVE_RELOAD'),('reload','REFERENCE_SAVE_RELOAD')):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as tmp:
                _,r=self.child_protocol_run(Path(tmp),mode)
                self.assertEqual(r['failure_stage'],stage);self.assertEqual(r['preparation'],'NOT_RUN')
                self.assertNotIn('untrusted detail',str(r));self.assertNotIn('not disclosed',str(r))
                if mode=='source':self.assertEqual(r['source_grid'],'FAILED')
                else:
                    self.assertEqual(r['source_grid'],'PASS');self.assertEqual(r['reference_generation'],'PASS')
                    self.assertEqual(r['reference_save'],'FAILED');self.assertNotIn('reference_artifact',r)

    def test_protocol_child_success_and_monitor_denominator_no_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            work,r=self.child_protocol_run(Path(tmp),'success')
            self.assertEqual(r['status'],'EXPERT_TARGET_REFERENCE_TECHNICAL_PREPARATION_PASSED')
            self.assertEqual(r['preparation'],'PASS');self.assertFalse(r['pathology_confirmed_for_region'])
            self.assertFalse((work/'forward-intent.json').exists())
        with tempfile.TemporaryDirectory() as tmp,patch.dict(target.os.environ):
            output=Path(tmp)/'out'/'report.json'
            with patch('remind_mr_input_preflight.supervise',return_value={
                    'status':'STOP_MONITOR','child_launched':False,'cleanup_confirmed':True}):
                self.assertEqual(target.parent(output,Path('i'),target.INPUT_SHA,Path('r'),'a'*64),1)
            r=json.loads(output.read_text());self.assertEqual(r['not_run_cases'],1);self.assertEqual(r['failed_cases'],0)
            with self.assertRaisesRegex(target.TargetRejected,'output_exists'):target.parent(output,Path('i'),target.INPUT_SHA,Path('r'),'a'*64)


    def test_pinned_registry_refuses_replacement_and_cli_needs_external_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'registry.json';p.write_text('{}');original=p.read_bytes();pin=target.sha(original)
            p.write_text('{"forged":true}')
            with self.assertRaises(target.TargetRejected):target.json_pin(p,pin)
        argv=['p','--inputs','i','--inputs-sha256',target.INPUT_SHA,'--case',target.CASE,'--prepare-reference-only','--output','o']
        with patch.object(target.sys,'argv',argv),patch.object(target,'parent') as run:
            with self.assertRaises(SystemExit):target.main()
            run.assert_not_called()


if __name__=='__main__':unittest.main()
