"""Protocol fixtures only: manual matrices, no fit/optimizer/encoder calls."""
import copy
import io
import json
import tempfile
import unittest
import zipfile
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



def real_development_refs():
    base = 'Annotation_Projects/p5-vs004-expert-features-20261101/'
    names = {'report': base+'report.json', 'features': base+'expert-features.npz',
             'receipt': base+'execution-receipt.json', 'cohort': 'Annotation_Projects/classification-prototype-45/cohort.json'}
    return {key: {'path': name, 'sha256': head.DEV_PINS[key]} for key, name in names.items()}


def protocol_fit_envelope():
    """Manual format fixture; no optimizer/training event is represented."""
    old = model(); weight, bias = old['weight'], old['bias']
    return {'weight': weight, 'bias': bias, 'metadata': {
        'schema': 'MUI_RESEARCH_FIT_ENVELOPE_V1', 'contract': head.contract(),
        'origin': 'PROTOCOL_FIXTURE', 'declared_trained': False,
        'data_manifest_sha256': 'c'*64, 'patient_split_sha256': 'd'*64,
        'training_receipt_sha256': None,
        'arrays_sha256': {key: head.array_sha(old[key]) for key in ('weight', 'bias')}}}


REAL_PRESENT = all((head.ROOT/ref['path']).is_file() for ref in real_development_refs().values())


class DevelopmentPreparationTests(unittest.TestCase):
    @unittest.skipUnless(REAL_PRESENT, 'local reviewed VS004 artifact absent; no inference or download fallback')
    def test_real_candidate_manifest_actual_io_and_default_unexecutable_fit_request(self):
        refs = real_development_refs(); row = head.real_development_candidate(refs)
        self.assertEqual(row['origin'], 'REAL_FROZEN_ENCODER')
        self.assertEqual(row['label_tier'], 'EXPERT_CLINICAL_LINKED_TARGET')
        for flag in ('usable_for_training', 'real_fit_allowed', 'pathology_confirmed_for_region', 'lesion_type_admission'):
            self.assertIs(row[flag], False)
        self.assertEqual(row['type_status'], 'unknown'); self.assertFalse(row['label_is_prediction'])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'candidates.json'; pin = head.save_development_manifest(path, [row])
            loaded = head.load_development_manifest(path, expected_sha256=pin)
            self.assertEqual(loaded['candidates'], [row])
            request = head.prepare_development_fit_request(path, expected_sha256=pin)
            self.assertEqual(request['status'], 'NOT_READY'); self.assertFalse(request['executable'])
            self.assertIsNone(request['execution_argv']); self.assertIsNone(request['authorization_reference'])
            self.assertEqual(request['fit_runs'], 0); self.assertEqual(len(request['patients']), 1)
            with self.assertRaisesRegex(head.TypeProtocolRejected, 'source_only_is_not_generalization'):
                head.prepare_development_fit_request(path, expected_sha256=pin, claim_generalization=True)
            with self.assertRaisesRegex(head.TypeProtocolRejected, 'publication_exists'):
                head.save_development_manifest(path, [row])

    @unittest.skipUnless(REAL_PRESENT, 'local reviewed VS004 artifact absent')
    def test_real_candidate_cannot_mutate_qualification_label_or_reference(self):
        row = head.real_development_candidate(real_development_refs())
        for field, bad in (('label', 2), ('label_tier', 'LESION_LEVEL_PATHOLOGY'),
                           ('real_fit_allowed', True), ('type_status', 'glioma'),
                           ('reference_condition', 'PREDICTED_MASK'), ('origin', 'PROTOCOL_FIXTURE')):
            changed = copy.deepcopy(row); changed[field] = bad
            with self.subTest(field=field), self.assertRaisesRegex(head.TypeProtocolRejected, 'development_candidate_changed'):
                head.validate_development_candidates([changed])
        changed = copy.deepcopy(row); changed['identity']['mask_sha256'] = 'f'*64
        with self.assertRaises(head.TypeProtocolRejected): head.validate_development_candidates([changed])

    def test_candidate_pins_paths_and_fixture_impersonation_reject_before_real_reader(self):
        for mode in ('pin', 'missing', 'outside', 'fixture', 'bad_path_type'):
            refs = real_development_refs()
            if mode == 'pin': refs['features']['sha256'] = 'f'*64
            elif mode == 'missing': del refs['receipt']
            elif mode == 'outside': refs['features']['path'] = '/tmp/untrusted-features.npz'
            elif mode == 'fixture': refs['report']['sha256'] = head.sha_bytes(b'PROTOCOL_FIXTURE')
            else: refs['features']['path'] = None
            with self.subTest(mode=mode), patch.object(head, 'read_pinned_json') as reader, self.assertRaises(head.TypeProtocolRejected):
                head.real_development_candidate(refs)
            reader.assert_not_called()

    def test_sealed_source_aliases_cross_split_and_duplicates_rejected(self):
        row = {'identity': packet('VS-SEG-004')['identity'], 'source_dataset': 'vs-seg', 'split': 'train'}
        for patient, source in (('VS-SEG-240', 'vs-seg'), ('case_240', 'TCIA-VS-SEG'),
                                ('VS-SEG-202', 'vs-seg'), ('VS-SEG-002', 'vs-seg'),
                                ('VS-SEG-240', 'unrelated-source')):
            changed = copy.deepcopy(row); changed['identity']['patient_id'] = patient; changed['source_dataset'] = source
            with self.subTest(patient=patient, source=source), self.assertRaises(head.TypeProtocolRejected):
                head.validate_development_candidates([changed])
        other = copy.deepcopy(row); other['split'] = 'val'
        with self.assertRaisesRegex(head.TypeProtocolRejected, 'cross_split'):
            head.validate_development_candidates([row, other])
        with self.assertRaisesRegex(head.TypeProtocolRejected, 'duplicate_lesion'):
            head.validate_development_candidates([row, row])

    def test_protocol_envelope_safe_io_separate_from_real_fit_or_old_inference(self):
        fixture = protocol_fit_envelope()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'schema-only.npz'
            pin = head.save_fit_envelope(path, fixture, expected_manifest_sha256='c'*64, expected_split_sha256='d'*64)
            result = head.load_fit_envelope(path, expected_sha256=pin,
                expected_manifest_sha256='c'*64, expected_split_sha256='d'*64)
            for flag in ('training_receipt_consistent', 'trained_verified', 'training_event_attested',
                         'research_execution_admitted', 'product_admitted'):
                self.assertFalse(result['inspection'][flag])
            self.assertTrue(result['inspection']['structure_valid']); self.assertFalse(result['weight'].flags.writeable)
            with self.assertRaises(head.TypeProtocolRejected): head.infer_protocol(result, packet(), packet()['identity'])
            with self.assertRaisesRegex(head.TypeProtocolRejected, 'publication_exists'):
                head.save_fit_envelope(path, fixture, expected_manifest_sha256='c'*64, expected_split_sha256='d'*64)
            with self.assertRaisesRegex(head.TypeProtocolRejected, 'file_sha'):
                head.load_fit_envelope(path, expected_sha256='f'*64, expected_manifest_sha256='c'*64, expected_split_sha256='d'*64)

    def test_envelope_bad_contract_arrays_training_claim_and_external_binding(self):
        for mode in ('class_order', 'shape', 'dtype', 'nan', 'digest', 'claim', 'manifest', 'split', 'extra_approval'):
            obj = protocol_fit_envelope()
            if mode == 'class_order': obj['metadata']['contract']['classes'].reverse()
            elif mode == 'shape': obj['weight'] = obj['weight'][:, :767]
            elif mode == 'dtype': obj['weight'] = obj['weight'].astype(np.float64)
            elif mode == 'nan': obj['weight'][0, 0] = np.nan
            elif mode == 'digest': obj['weight'][0, 0] += 1
            elif mode == 'claim': obj['metadata']['declared_trained'] = True
            elif mode == 'manifest': obj['metadata']['data_manifest_sha256'] = 'f'*64
            elif mode == 'split': obj['metadata']['patient_split_sha256'] = 'f'*64
            else: obj['metadata']['product_admitted'] = True
            with self.subTest(mode=mode), self.assertRaises(head.TypeProtocolRejected):
                head.inspect_fit_envelope(obj, expected_manifest_sha256='c'*64, expected_split_sha256='d'*64)

    def test_fabricated_receipt_cannot_attest_real_training_or_grant_execution(self):
        obj = protocol_fit_envelope(); obj['metadata'].update(origin='REAL_RESEARCH_FIT_CLAIM', declared_trained=True)
        with self.assertRaisesRegex(head.TypeProtocolRejected, 'fit_receipt_missing'):
            head.inspect_fit_envelope(obj, expected_manifest_sha256='c'*64, expected_split_sha256='d'*64)
        receipt = {'schema': 'MUI_CPU_FIT_RECEIPT_V1', 'origin': 'REAL_CPU_FIT', 'status': 'COMPLETED',
            'fit_runs': 1, 'data_manifest_sha256': 'c'*64, 'patient_split_sha256': 'd'*64,
            'contract': head.contract(), 'arrays_sha256': obj['metadata']['arrays_sha256']}
        # This is an adversarial manual document, not a real execution receipt.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'forged-receipt.json'; raw = json.dumps(receipt).encode(); path.write_bytes(raw)
            pin = head.sha_bytes(raw); obj['metadata']['training_receipt_sha256'] = pin
            status = head.inspect_fit_envelope(obj, expected_manifest_sha256='c'*64,
                expected_split_sha256='d'*64, receipt_path=path, receipt_sha256=pin)
            self.assertTrue(status['training_receipt_consistent'])
            self.assertFalse(status['trained_verified']); self.assertFalse(status['training_event_attested'])
            self.assertFalse(status['research_execution_admitted']); self.assertFalse(status['product_admitted'])
            receipt['data_manifest_sha256'] = 'f'*64; raw = json.dumps(receipt).encode(); path.write_bytes(raw)
            pin = head.sha_bytes(raw); obj['metadata']['training_receipt_sha256'] = pin
            with self.assertRaisesRegex(head.TypeProtocolRejected, 'fit_receipt_binding'):
                head.inspect_fit_envelope(obj, expected_manifest_sha256='c'*64,
                    expected_split_sha256='d'*64, receipt_path=path, receipt_sha256=pin)

    def test_corrupted_staging_file_is_not_published_and_failure_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'schema-only.npz'; original = head.load_fit_envelope
            def corrupt(p, **kwargs):
                with p.open('ab') as stream: stream.write(b'CORRUPTION')
                return original(p, **kwargs)
            with patch.object(head, 'load_fit_envelope', side_effect=corrupt), self.assertRaises(head.TypeProtocolRejected):
                head.save_fit_envelope(path, protocol_fit_envelope(), expected_manifest_sha256='c'*64, expected_split_sha256='d'*64)
            self.assertFalse(path.exists()); self.assertEqual(list(Path(tmp).iterdir()), [])
            original_link = head.os.link
            def corrupt_after_stage(src, dst):
                with Path(src).open('ab') as stream: stream.write(b'AFTER_STAGE_CORRUPTION')
                original_link(src, dst)
            with patch.object(head.os, 'link', side_effect=corrupt_after_stage), self.assertRaises(head.TypeProtocolRejected):
                head.save_fit_envelope(path, protocol_fit_envelope(), expected_manifest_sha256='c'*64, expected_split_sha256='d'*64)
            self.assertFalse(path.exists()); self.assertEqual(list(Path(tmp).iterdir()), [])
            with patch.object(head.os, 'link', side_effect=OSError('publication refused')), self.assertRaises(OSError):
                head.save_fit_envelope(path, protocol_fit_envelope(), expected_manifest_sha256='c'*64, expected_split_sha256='d'*64)
            self.assertFalse(path.exists()); self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_npy_header_bombs_wrong_dtype_and_payload_stop_before_numpy_load(self):
        def npy(shape, dtype, *, fortran=False, payload=b''):
            stream = io.BytesIO()
            np.lib.format.write_array_header_1_0(stream, {'descr': np.lib.format.dtype_to_descr(np.dtype(dtype)),
                'fortran_order': fortran, 'shape': shape})
            return stream.getvalue()+payload
        for mode in ('huge_shape', 'object', 'fortran', 'truncated', 'extra', 'metadata_huge', 'version', 'duplicate', 'compression'):
            weight = npy((3, 768), 'f4', payload=b'\0'*(3*768*4))
            bias = npy((3,), 'f4', payload=b'\0'*12)
            metadata = npy((1,), 'u1', payload=b'0')
            if mode == 'huge_shape': weight = npy((2**40,), 'f4')
            elif mode == 'object': weight = npy((3, 768), 'O')
            elif mode == 'fortran': weight = npy((3, 768), 'f4', fortran=True, payload=b'\0'*(3*768*4))
            elif mode == 'truncated': weight = weight[:-1]
            elif mode == 'extra': weight += b'x'
            elif mode == 'metadata_huge': metadata = npy((2**40,), 'u1')
            elif mode == 'version': weight = b'\x93NUMPY\x03\x00'+weight[8:]
            else: metadata = npy((1,), 'u1', payload=b'0')
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, 'w', zipfile.ZIP_BZIP2 if mode == 'compression' else zipfile.ZIP_DEFLATED) as z:
                z.writestr('weight.npy', weight); z.writestr('bias.npy', bias)
                z.writestr('metadata_json.npy', metadata)
                if mode == 'duplicate':
                    with self.assertWarns(UserWarning): z.writestr('weight.npy', weight)
            raw = stream.getvalue()
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp)/'bad.npz'; path.write_bytes(raw)
                with patch.object(head.np, 'load') as loader, self.assertRaises(head.TypeProtocolRejected):
                    head.load_fit_envelope(path, expected_sha256=head.sha_bytes(raw),
                        expected_manifest_sha256='c'*64, expected_split_sha256='d'*64)
                loader.assert_not_called()


if __name__=='__main__':unittest.main()
