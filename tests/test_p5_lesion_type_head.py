"""Protocol fixtures only: manual matrices, no fit/optimizer/encoder calls."""
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from experiments import p5_lesion_type_head as head


def packet(patient='fixture-01'):
    features=np.zeros((4,768),np.float32)
    features[0,0]=2;features[1,0]=4;features[2,1]=8;features[3,1]=10
    indices=np.array([0,1],np.int64)
    identity={k:'a'*64 for k in head.SHA_FIELDS}
    identity.update(patient_id=patient,lesion_id='lesion-1',feature_sha256=head.array_sha(features),
                    lesion_token_indices_sha256=head.array_sha(indices))
    return {'schema':'MUI_BOUND_LESION_TOKEN_PACKET_V1','contract':head.contract(),'identity':identity,
            'features':features,'lesion_indices':indices,'lesion_indices_sha256':head.array_sha(indices),
            'usable_for_training':True,'data_role':'APPROVED_LESION_FEATURE_DEVELOPMENT'}


def model():
    weight=np.zeros((3,768),np.float32);weight[:,0]=[1,2,-1]
    return head.protocol_model(weight,np.array([0,1,2],np.float32))


def records():
    result=[];evidence={}
    for split in ('train','val','test'):
        for label in range(3):
            p=packet(f'fixture-{split}-{label}')
            r={'packet':p,'source_dataset':'PROTOCOL_FIXTURE','split':split,'label':label,'artifact_sha256':'c'*64}
            key=head._patient_key(p['identity']['patient_id'],r['source_dataset'])+'::lesion-1'
            ev={'scope':'LESION_LEVEL_PATHOLOGY','identity':p['identity'],'label':label,
                'source_pairing_verified':True,'geometry_admitted':True,'artifact_sha256':'c'*64}
            evidence[key]=ev;r['label_evidence_sha256']=head.sha_bytes(json.dumps(ev,sort_keys=True).encode())
            result.append(r)
    return result,evidence


class LesionTypeHeadTests(unittest.TestCase):
    def test_manual_linear_numeric_and_unknown_type(self):
        p=packet();m=model();out=head.infer_protocol(m,p,p['identity'])
        self.assertEqual(out['research_logits'],[3.,7.,-1.])
        self.assertEqual(out['identity'],p['identity'])
        self.assertEqual(out['type_status'],'unknown');self.assertIsNone(out['type_prediction'])
        self.assertFalse(out['trained']);self.assertFalse(out['lesion_type_admission'])
        self.assertEqual(sum(a.size for a in (m['weight'],m['bias'])),2307)

    def test_source_mask_feature_and_indices_binding_negatives(self):
        for field in head.IDENTITY_FIELDS:
            p=packet();expected=copy.deepcopy(p['identity'])
            p['identity'][field]='b'*64 if field in head.SHA_FIELDS else 'other'
            with self.subTest(field=field),self.assertRaises(head.TypeProtocolRejected):
                head.pool_bound_features(p,expected)
        p=packet();expected=copy.deepcopy(p['identity']);p['features'][0,0]+=1
        with self.assertRaisesRegex(head.TypeProtocolRejected,'feature_array_digest'):
            head.pool_bound_features(p,expected)
        p=packet();expected=copy.deepcopy(p['identity']);p['lesion_indices']=np.array([2,3],np.int64)
        p['lesion_indices_sha256']=head.array_sha(p['lesion_indices'])
        with self.assertRaisesRegex(head.TypeProtocolRejected,'lesion_indices_digest'):
            head.pool_bound_features(p,expected)

    def test_bad_shape_nonfinite_and_representation(self):
        for mode in ('nan','shape','representation','class_order','indices'):
            p=packet()
            if mode=='nan':p['features'][0,1]=np.nan
            elif mode=='shape':p['features']=p['features'][:,:767]
            elif mode=='representation':p['contract']['representation']='ROI_64_CUBE'
            elif mode=='class_order':p['contract']['classes'].reverse()
            else:p['lesion_indices']=np.array([4],np.int64)
            with self.subTest(mode=mode),self.assertRaises(head.TypeProtocolRejected):
                head.pool_bound_features(p,p['identity'])

    def test_model_safe_roundtrip_external_sha_and_no_fake_training(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'model.npz';m=model();sha=head.save_model(path,m)
            restored=head.load_model(path,expected_sha256=sha,expected_contract=head.contract())
            p=packet();self.assertEqual(head.infer_protocol(restored,p,p['identity'])['research_logits'],[3.,7.,-1.])
            self.assertFalse(restored['weight'].flags.writeable)
            with self.assertRaises(FileExistsError):head.save_model(path,m)
            with self.assertRaisesRegex(head.TypeProtocolRejected,'model_file_sha'):
                head.load_model(path,expected_sha256='b'*64,expected_contract=head.contract())
        for mode in ('classes','trained','calibrated','weight','nan','shape'):
            m=model()
            if mode=='classes':m['metadata']['contract']['classes'].reverse()
            elif mode in {'trained','calibrated'}:m['metadata'][mode]=True
            elif mode=='weight':m['weight'][0,0]+=1
            elif mode=='nan':m['bias'][0]=np.nan
            else:m['weight']=np.zeros((2,768),np.float32)
            with self.subTest(mode=mode),self.assertRaises(head.TypeProtocolRejected):head.validate_model(m,head.contract())

    def test_model_snapshot_path_replacement_and_oversize(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'head.npz';other=Path(tmp)/'other.npz';sha=head.save_model(path,model())
            changed=model();changed['weight']+=1
            changed=head.protocol_model(changed['weight'],changed['bias']);head.save_model(other,changed)
            original,replacement=path.read_bytes(),other.read_bytes();real_open=Path.open
            opened=[]
            class AfterRead(io.BytesIO):
                def read(self,size=-1):
                    data=super().read(size);path.write_bytes(replacement);return data
            def after(p,*args,**kwargs):
                if p==path and args==('rb',):opened.append(p);return AfterRead(original)
                return real_open(p,*args,**kwargs)
            with patch.object(Path,'open',after):loaded=head.load_model(path,expected_sha256=sha,expected_contract=head.contract())
            self.assertEqual(loaded['weight'][0,0],1);self.assertEqual(len(opened),1)
            with self.assertRaisesRegex(head.TypeProtocolRejected,'model_file_sha'):head.load_model(path,expected_sha256=sha,expected_contract=head.contract())
            path.write_bytes(b'x'*(1024**2+1))
            with patch.object(np,'load') as loader,self.assertRaisesRegex(head.TypeProtocolRejected,'snapshot_size'):
                head.load_model(path,expected_sha256=sha,expected_contract=head.contract())
            loader.assert_not_called()

    def test_protocol_input_split_success_no_training(self):
        r,e=records();out=head.validate_training_records(r,e)
        self.assertEqual(out['records'],9);self.assertFalse(out['fit_executed'])

    def test_sealed_patient_alias_and_split_overlap_refused(self):
        for alias in ('VS-SEG-240','case_240','tcia-vs-seg::case_240','VS-SEG-002'):
            r,e=records();r[0]['packet']['identity']['patient_id']=alias;r[0]['source_dataset']='vs-seg'
            with self.subTest(alias=alias),self.assertRaisesRegex(head.TypeProtocolRejected,'sealed_or_unapproved'):
                head.validate_training_records(r,e)
        r,e=records();r[3]=copy.deepcopy(r[0]);r[3]['split']='val'
        with self.assertRaisesRegex(head.TypeProtocolRejected,'cross_split_overlap'):head.validate_training_records(r,e)
        r,e=records();r.append(copy.deepcopy(r[0]))
        with self.assertRaisesRegex(head.TypeProtocolRejected,'duplicate_lesion'):head.validate_training_records(r,e)

    def test_label_source_geometry_and_missing_class_refused(self):
        for mode in ('registry','geometry','source','label','usable','roi','artifact'):
            r,e=records();first=next(iter(e))
            if mode=='registry':e={}
            elif mode=='geometry':e[first]['geometry_admitted']=False
            elif mode=='source':e[first]['source_pairing_verified']=False
            elif mode=='label':r[0]['label']=2
            elif mode=='usable':r[0]['packet']['usable_for_training']=False
            elif mode=='artifact':r[0]['artifact_sha256']='d'*64
            else:r[0]['packet']['schema']='ROI_CUBE_64'
            with self.subTest(mode=mode),self.assertRaises(head.TypeProtocolRejected):head.validate_training_records(r,e)
        r,e=records();r=[a for a in r if a['label']!=2]
        with self.assertRaisesRegex(head.TypeProtocolRejected,'three_class'):head.validate_training_records(r,e)

    def test_prepare_inventory_keeps_denominators_and_known_failures(self):
        c={'records':[{'patient_id':f'ReMIND-{n:03}','source_dataset':'ReMIND','split':'train','label':2} for n in (2,8,22)]}
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'cohort.json';path.write_text(json.dumps(c))
            out=head.prepare_only(path)
            self.assertEqual(out['total_records'],3);self.assertEqual(out['not_ready_records'],3)
            self.assertEqual(out['status'],'NOT_READY');self.assertFalse(out['fit_executed'])
            for index in (1,2):self.assertIn('current_mr_grid_rejected_no_override',out['items'][index]['blockers'])
            self.assertEqual(out['proposed_fit']['parameters'],2307)
            self.assertIn('one_cpu_linear_fit_after_patient_split_and_evidence_gates',out['proposed_fit']['authorization_needed'])


    def bridge_fixture(self, root):
        manifest={'schema':'MUI_TYPE_FEATURE_MANIFEST_V1','records':[]}
        registry={'schema':'MUI_TRUSTED_LESION_REGISTRY_V1','approval_scope':'PROTOCOL_FIXTURE_ONLY','entries':{}}
        r,e=records()
        for i,record in enumerate(r):
            file=root/f'feature-{i}.npz'
            sha=head.write_protocol_feature_file(file,record['packet'],source_dataset='PROTOCOL_FIXTURE',label=record['label'])
            entry=next(ev for ev in e.values() if ev['identity']==record['packet']['identity']).copy()
            entry.update(artifact_sha256=sha,purpose='PROTOCOL_FIXTURE_ONLY',source_dataset='PROTOCOL_FIXTURE',
                         split=record['split'],allowed_uses=[record['split']],evidence_document_sha256='d'*64)
            key=f'entry-{i}';registry['entries'][key]=entry
            manifest['records'].append({'path':file.name,'artifact_sha256':sha,'registry_key':key,'split':record['split']})
        mp,rp=root/'manifest.json',root/'registry.json'
        mp.write_text(json.dumps(manifest));rp.write_text(json.dumps(registry))
        return mp,rp,manifest,registry

    def bridge_load(self, mp, rp):
        return head.load_training_manifest(mp,manifest_sha256=head.sha_bytes(mp.read_bytes()),
            registry_path=rp,registry_sha256=head.sha_bytes(rp.read_bytes()))

    def test_file_bridge_actual_io_to_manual_head_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);mp,rp,_,_=self.bridge_fixture(root)
            loaded,result=self.bridge_load(mp,rp)
            self.assertEqual(result['protocol_fixture_records'],9)
            self.assertEqual(result['real_trainable_features'],0);self.assertFalse(result['real_fit_allowed'])
            self.assertEqual(result['status'],'PROTOCOL_FILE_BRIDGE_PASSED_NOT_FIT_READY')
            p=loaded[0]['packet'];self.assertEqual(p['features'].tobytes(),packet()['features'].tobytes())
            model_path=root/'manual-head.npz';sha=head.save_model(model_path,model())
            m=head.load_model(model_path,expected_sha256=sha,expected_contract=head.contract())
            self.assertEqual(head.infer_protocol(m,p,p['identity'])['research_logits'],[3.,7.,-1.])

    def test_file_bridge_bad_registry_hash_stops_before_array_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            mp,rp,_,_=self.bridge_fixture(Path(tmp))
            with patch.object(np,'load') as loader,self.assertRaisesRegex(head.TypeProtocolRejected,'file_sha'):
                head.load_training_manifest(mp,manifest_sha256=head.sha_bytes(mp.read_bytes()),registry_path=rp,registry_sha256='a'*64)
            loader.assert_not_called()

    def test_file_bridge_registry_and_identity_negative_controls(self):
        for mode in ('missing_document','label','source','mask','use','fake_real','artifact','sealed','overlap','missing_class'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as tmp:
                mp,rp,manifest,registry=self.bridge_fixture(Path(tmp));ev=registry['entries']['entry-0']
                if mode=='missing_document':del ev['evidence_document_sha256']
                elif mode=='label':ev['label']=2
                elif mode=='source':ev['source_dataset']='OTHER'
                elif mode=='mask':ev['identity']['mask_version']='b'*64
                elif mode=='use':ev['allowed_uses']=['test']
                elif mode=='fake_real':registry['approval_scope']='APPROVED_REAL_FIT'
                elif mode=='artifact':manifest['records'][0]['artifact_sha256']='e'*64
                elif mode=='sealed':ev['identity']['patient_id']='case_240';ev['source_dataset']='vs-seg'
                elif mode=='overlap':
                    manifest['records'][3]=copy.deepcopy(manifest['records'][0]);manifest['records'][3]['split']='val'
                    ev['allowed_uses']=['val'];ev['split']='val'
                else:manifest['records']=[r for i,r in enumerate(manifest['records']) if i%3!=2]
                mp.write_text(json.dumps(manifest));rp.write_text(json.dumps(registry))
                with self.assertRaises(head.TypeProtocolRejected):self.bridge_load(mp,rp)

    def test_training_file_metadata_forgery_roi_and_snapshot_race(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);mp,rp,manifest,registry=self.bridge_fixture(root)
            path=root/manifest['records'][0]['path'];entry=registry['entries']['entry-0']
            original=path.read_bytes();expected_sha=head.sha_bytes(original)
            with np.load(io.BytesIO(original),allow_pickle=False) as data:
                arrays={k:data[k].copy() for k in data.files}
            for mode in ('real_claim','wrong_contract','wrong_shape','nan','roi'):
                a=copy.deepcopy(arrays);metadata=json.loads(a['metadata_json'].tobytes())
                if mode=='real_claim':metadata['data_origin']='REAL_EXTRACTED';metadata['real_fit_allowed']=True
                elif mode=='wrong_contract':metadata['contract']['classes'].reverse()
                elif mode=='wrong_shape':a['features']=a['features'][:,:767]
                elif mode=='nan':a['features'][0,0]=np.nan
                else:metadata['schema']='ROI_CUBE_64'
                a['metadata_json']=np.frombuffer(json.dumps(metadata).encode(),np.uint8)
                with path.open('wb') as stream:np.savez_compressed(stream,**a)
                sha=head.sha_bytes(path.read_bytes());ev=dict(entry,artifact_sha256=sha)
                with self.subTest(mode=mode),self.assertRaises(head.TypeProtocolRejected):
                    head.load_training_feature_file(path,expected_sha256=sha,evidence=ev)
            replacement=path.read_bytes();path.write_bytes(original);opened=[];real_open=Path.open
            class ReplaceAfter(io.BytesIO):
                def read(self,size=-1):
                    captured=super().read(size);path.write_bytes(replacement);return captured
            def intercept(p,*args,**kwargs):
                if p==path and args==('rb',):opened.append(p);return ReplaceAfter(original)
                return real_open(p,*args,**kwargs)
            with patch.object(Path,'open',intercept):
                p=head.load_training_feature_file(path,expected_sha256=expected_sha,evidence=entry)
            self.assertEqual(len(opened),1);self.assertEqual(p['features'].tobytes(),packet()['features'].tobytes())
            with self.assertRaisesRegex(head.TypeProtocolRejected,'file_sha'):
                head.load_training_feature_file(path,expected_sha256=expected_sha,evidence=entry)

    def test_registry_snapshot_replacement_and_no_real_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            mp,rp,_,registry=self.bridge_fixture(Path(tmp))
            original=rp.read_bytes();expected=head.sha_bytes(original)
            registry['approval_scope']='APPROVED_REAL_FIT';replacement=json.dumps(registry).encode()
            real_open=Path.open;opened=[]
            class After(io.BytesIO):
                def read(self,size=-1):
                    data=super().read(size);rp.write_bytes(replacement);return data
            def intercept(p,*args,**kwargs):
                if p==rp and args==('rb',):opened.append(p);return After(original)
                return real_open(p,*args,**kwargs)
            with patch.object(Path,'open',intercept):
                _,r=head.load_training_manifest(mp,manifest_sha256=head.sha_bytes(mp.read_bytes()),registry_path=rp,registry_sha256=expected)
            self.assertFalse(r['real_fit_allowed']);self.assertEqual(len(opened),1)
            with self.assertRaisesRegex(head.TypeProtocolRejected,'file_sha'):
                head.read_pinned_json(rp,expected)
            with self.assertRaisesRegex(head.TypeProtocolRejected,'real_registry_approval'):
                self.bridge_load(mp,rp)



if __name__=='__main__':unittest.main()
