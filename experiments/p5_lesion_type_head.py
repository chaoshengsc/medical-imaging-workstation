"""Research-only bound lesion token classifier protocol; no fitting or product admission.

A CPU linear head consumes the mean of frozen, explicitly bound lesion tokens.
Manual fixture weights verify engineering only. Every output type stays unknown.
The prepare-only CLI inventories the old ROI cohort; it never calls an encoder,
optimizer, or training routine and cannot relabel ROI cubes as token features.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import tempfile
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from p5_classification_dataset import NONTRAIN_VS_CASES, QUARANTINED_BRATS_EVAL_CASES, _patient_key

CLASSES = ('schwannoma', 'meningioma', 'glioma')
REPRESENTATION = 'NEUROVFM_VOXEL_SUPPORT_V2_LESION_TOKEN_MEAN_768_V1'
COVERAGE = 'SOURCE_VOXEL_SUPPORT_PATCH_COVERAGE_V2'
ENCODER_SHA = '744cf058edf34be85118dd2b5410da6fa50dc0ebad648c73ead86eceb1398fc7'
NORMALIZATION_SHA = 'c7a4ef6aa982611f067b36aa3a9847fe4f20798dbd6642ff58d210100bbfaef9'
SOURCE_SHA = '2e077d2c27d09a6f2587f416800a689268c2220060e20ca56c4d2e1ebc952cdb'
IDENTITY_FIELDS = {'patient_id', 'lesion_id', 'mask_version', 'mask_sha256', 'source_binding_sha256',
                   'source_geometry_sha256', 'processed_geometry_sha256', 'feature_sha256', 'lesion_token_indices_sha256'}
SHA_FIELDS = IDENTITY_FIELDS - {'patient_id', 'lesion_id'}
ROOT = Path(__file__).resolve().parents[1]
DEV_PINS = {
    'report': 'a21dc3ae900a20e0b9c8cf8f8400591be14d689938e4b60289eb8f0e4542b28d',
    'features': '1dcfb388e080517df3f48132af021614e390b89d281c18f3bbc78e51f6031e1a',
    'receipt': '9a0c95f50a94a427c1fad40ab65a965b89d3abd801df5b7e4a7f60b9f83c2c73',
    'cohort': '616f3ba2bbeedaf50d7f8ee27c4dd453eea32436111a1849195a2fdb2473c218'}


class TypeProtocolRejected(ValueError):
    pass


def require(ok, code):
    if not ok:
        raise TypeProtocolRejected(code)


def sha_bytes(payload):
    return hashlib.sha256(payload).hexdigest()


def array_sha(array):
    return sha_bytes(np.ascontiguousarray(array).tobytes())


def contract():
    return {'representation': REPRESENTATION, 'encoder_sha256': ENCODER_SHA,
            'normalization_config_sha256': NORMALIZATION_SHA, 'official_source_sha256': SOURCE_SHA,
            'coverage_contract': COVERAGE, 'pooling': 'UNWEIGHTED_BOUND_LESION_TOKEN_MEAN',
            'dim': 768, 'classes': list(CLASSES), 'feature_standardization': 'NONE'}


def checked_identity(identity):
    require(isinstance(identity, dict) and set(identity) == IDENTITY_FIELDS, 'identity_fields')
    require(all(isinstance(v, str) and v.strip() for v in identity.values()), 'empty_identity')
    require(all(len(identity[k]) == 64 and all(c in '0123456789abcdef' for c in identity[k])
                for k in SHA_FIELDS), 'identity_digest')


def pool_bound_features(packet, expected_identity):
    require(packet.get('schema') == 'MUI_BOUND_LESION_TOKEN_PACKET_V1', 'feature_representation_not_token_packet')
    require(packet.get('contract') == contract(), 'feature_representation_contract')
    identity = packet.get('identity')
    checked_identity(identity); checked_identity(expected_identity)
    require(identity == expected_identity, 'feature_source_or_mask_binding_changed')
    features, indices = packet['features'], packet['lesion_indices']
    require(isinstance(features, np.ndarray) and features.dtype == np.float32 and features.ndim == 2
            and 0 < len(features) <= 512 and features.shape[1] == 768 and np.isfinite(features).all(), 'feature_values')
    require(array_sha(features) == identity['feature_sha256'], 'feature_array_digest')
    require(isinstance(indices, np.ndarray) and indices.dtype == np.int64 and indices.ndim == 1
            and 0 < len(indices) <= len(features) and (indices >= 0).all() and (indices < len(features)).all()
            and len(set(indices.tolist())) == len(indices), 'lesion_indices')
    require(packet.get('lesion_indices_sha256') == array_sha(indices) == identity['lesion_token_indices_sha256'], 'lesion_indices_digest')
    return features[indices].mean(axis=0, dtype=np.float32)


def validate_model(model, expected_contract):
    metadata = model['metadata']
    require(expected_contract == contract() and metadata.get('contract') == expected_contract, 'model_contract_or_class_order')
    require(metadata.get('schema') == 'MUI_LESION_LINEAR_RESEARCH_HEAD_V1'
            and metadata.get('weight_origin') == 'MANUALLY_SPECIFIED_PROTOCOL_FIXTURE'
            and metadata.get('trained') is False and metadata.get('calibrated') is False
            and metadata.get('training_evidence_sha256') is None, 'unverified_model_training_claim')
    for name, shape in (('weight', (3, 768)), ('bias', (3,))):
        a = model[name]
        require(isinstance(a, np.ndarray) and a.dtype == np.float32 and a.shape == shape
                and np.isfinite(a).all(), 'model_array_shape_or_values')
        require(metadata.get('arrays_sha256', {}).get(name) == array_sha(a), 'model_weight_digest')


def protocol_model(weight, bias):
    """Accept explicit fixture matrices, never initialize/train or claim learned weights."""
    model = {'weight': weight, 'bias': bias,
             'metadata': {'schema': 'MUI_LESION_LINEAR_RESEARCH_HEAD_V1', 'contract': contract(),
                          'weight_origin': 'MANUALLY_SPECIFIED_PROTOCOL_FIXTURE', 'trained': False,
                          'calibrated': False, 'training_evidence_sha256': None,
                          'arrays_sha256': {'weight': array_sha(weight), 'bias': array_sha(bias)}}}
    validate_model(model, contract())
    return model


def bounded_snapshot(path, limit):
    with Path(path).open('rb') as stream:
        snapshot = stream.read(limit+1)
    require(0 < len(snapshot) <= limit, 'snapshot_size')
    return snapshot


def load_model(path, *, expected_sha256, expected_contract):
    snapshot = bounded_snapshot(path, 1024**2)
    require(sha_bytes(snapshot) == expected_sha256, 'model_file_sha256')
    with zipfile.ZipFile(io.BytesIO(snapshot)) as archive:
        infos = archive.infolist()
        require(len(infos) == 3 and {i.filename for i in infos} == {'weight.npy', 'bias.npy', 'metadata_json.npy'}
                and all(0 < i.file_size <= 65536 and not i.flag_bits & 1 for i in infos), 'model_archive_members')
    with np.load(io.BytesIO(snapshot), allow_pickle=False) as data:
        encoded = data['metadata_json']
        require(encoded.dtype == np.uint8 and encoded.ndim == 1 and len(encoded) <= 32768, 'model_metadata')
        model = {k: data[k].copy() for k in ('weight', 'bias')}
        model['metadata'] = json.loads(encoded.tobytes())
    validate_model(model, expected_contract)
    model['file_sha256'] = expected_sha256
    for name in ('weight', 'bias'):
        model[name].setflags(write=False)
    return model


def save_model(path, model):
    validate_model(model, contract())
    stream = io.BytesIO()
    np.savez_compressed(stream, weight=model['weight'], bias=model['bias'], metadata_json=np.frombuffer(
        json.dumps(model['metadata'], sort_keys=True, allow_nan=False).encode(), dtype=np.uint8))
    snapshot = stream.getvalue(); expected_sha = sha_bytes(snapshot)
    require(len(snapshot) <= 1024**2, 'snapshot_size')
    with Path(path).open('xb') as output:
        output.write(snapshot)
    load_model(path, expected_sha256=expected_sha, expected_contract=contract())
    return expected_sha


def infer_protocol(model, packet, expected_identity):
    validate_model(model, contract())
    pooled = pool_bound_features(packet, expected_identity)
    logits = model['weight'] @ pooled + model['bias']
    require(np.isfinite(logits).all(), 'nonfinite_logits')
    # Research scores are never promoted by argmax, softmax, or caller flags.
    return {'schema': 'MUI_LESION_TYPE_RESEARCH_OUTPUT_V1', 'identity': dict(expected_identity),
            'lesion_indices_sha256': packet['lesion_indices_sha256'], 'contract': contract(),
            'research_logits': logits.tolist(), 'type_status': 'unknown', 'type_prediction': None,
            'lesion_type_admission': False, 'trained': False, 'calibrated': False,
            'weight_origin': 'MANUALLY_SPECIFIED_PROTOCOL_FIXTURE',
            'model_arrays_sha256': model['metadata']['arrays_sha256'].copy()}


def sealed_technical_packet(path, *, expected_sha256, expected_bindings, lesion_id, patient_id):
    """Only reads an existing sealed artifact; it never extracts new image features."""
    from neurovfm_lesion_feature_probe import load_research_features
    require(patient_id == 'VS-SEG-240' and expected_bindings.get('candidate') ==
            'ce900c6f62aece1030db878352b2e006078df748dd05deb5e358d7d0da30e8c0', 'sealed_artifact_patient_identity')
    arrays, metadata = load_research_features(path, expected_bindings, expected_file_sha=expected_sha256)
    require(metadata['usable_for_training'] is False, 'sealed_training_flag')
    require(expected_bindings['encoder'] == ENCODER_SHA and expected_bindings['normalization_config'] == NORMALIZATION_SHA
            and expected_bindings['official_source'] == SOURCE_SHA, 'feature_representation_contract')
    identity = {'patient_id': patient_id, 'lesion_id': lesion_id, 'mask_version': expected_bindings['candidate'],
                'mask_sha256': expected_bindings['mask'], 'source_binding_sha256': expected_bindings['source_binding'],
                'source_geometry_sha256': expected_bindings['source_geometry'],
                'processed_geometry_sha256': expected_bindings['processed_geometry'],
                'feature_sha256': array_sha(arrays['features']), 'lesion_token_indices_sha256':array_sha(arrays['lesion_indices'])}
    return {'schema': 'MUI_BOUND_LESION_TOKEN_PACKET_V1', 'contract': contract(), 'identity': identity,
            'features': arrays['features'], 'lesion_indices': arrays['lesion_indices'],
            'lesion_indices_sha256': array_sha(arrays['lesion_indices']), 'usable_for_training': False,
            'data_role': metadata['data_role']}


def validate_training_records(records, trusted_evidence):
    """Protocol validation against separately supplied trusted evidence, not ROI self-claims.

    No loader, fit, optimizer, or threshold estimation is performed here.
    The caller must separately establish trust in the external evidence registry.
    """
    require(bool(records), 'empty_training_records')
    patient_splits = {}; split_labels = defaultdict(set); seen_lesions = set()
    for record in records:
        packet = record['packet']; identity = packet['identity']
        key = _patient_key(identity['patient_id'], record['source_dataset'])
        split = record['split']
        require(split in {'train', 'val', 'test'}, 'invalid_split')
        require(key not in NONTRAIN_VS_CASES | QUARANTINED_BRATS_EVAL_CASES
                and packet.get('usable_for_training') is True
                and packet.get('data_role') == 'APPROVED_LESION_FEATURE_DEVELOPMENT', 'sealed_or_unapproved_feature')
        require(patient_splits.get(key, split) == split, 'patient_cross_split_overlap')
        patient_splits[key] = split
        lesion_key = key+'::'+identity['lesion_id']
        require(lesion_key not in seen_lesions, 'duplicate_lesion_record')
        seen_lesions.add(lesion_key)
        evidence = trusted_evidence.get(lesion_key)
        artifact_sha = record.get('artifact_sha256')
        require(isinstance(artifact_sha, str) and len(artifact_sha) == 64
                and all(c in '0123456789abcdef' for c in artifact_sha), 'external_feature_artifact_sha_missing')
        require(isinstance(evidence, dict) and evidence.get('artifact_sha256') == artifact_sha and evidence.get('scope') == 'LESION_LEVEL_PATHOLOGY'
                and evidence.get('source_pairing_verified') is True and evidence.get('geometry_admitted') is True
                and evidence.get('identity') == identity and evidence.get('label') == record['label']
                and record.get('label_evidence_sha256') == sha_bytes(json.dumps(evidence,sort_keys=True).encode()),
                'lesion_label_or_source_evidence_missing')
        require(type(record['label']) is int and record['label'] in range(3), 'invalid_class_label')
        pool_bound_features(packet, evidence['identity'])
        split_labels[split].add(record['label'])
    require(all(split_labels[s] == {0, 1, 2} for s in ('train', 'val', 'test')), 'three_class_split_coverage_missing')
    return {'status': 'PROTOCOL_INPUT_VALIDATED_NOT_TRAINED', 'records':len(records),
            'patients':len(patient_splits), 'fit_executed':False, 'lesion_type_admission':False}


def prepare_only(cohort_path):
    snapshot = bounded_snapshot(cohort_path, 2*1024**2)
    cohort = json.loads(snapshot)
    require(isinstance(cohort, dict) and isinstance(cohort.get('records'), list), 'cohort_schema')
    records = cohort['records']; require(bool(records), 'empty_cohort'); items = []; source_classes = defaultdict(set)
    counts = Counter(); seen = {}
    for r in records:
        key = _patient_key(r['patient_id'], r['source_dataset'])
        split = r['split']; label = r['label']; counts[(split,label)] += 1
        issues = ['roi_cube_is_not_frozen_768d_token_feature', 'no_bound_lesion_feature_artifact',
                  'no_trusted_lesion_pathology_and_source_pairing_registry', 'current_spatial_admission_not_proven']
        if key in NONTRAIN_VS_CASES | QUARANTINED_BRATS_EVAL_CASES:
            issues.append('sealed_or_development_quarantine')
        if key in seen and seen[key] != split:
            issues.append('patient_cross_split_overlap')
        seen[key] = split
        if r['patient_id'] in {'ReMIND-008','ReMIND-022'}:
            issues.append('current_mr_grid_rejected_no_override')
        if r['source_dataset'].casefold() == 'remind':
            issues.append('seg_explicit_mr_source_unverified')
        source_classes[r['source_dataset']].add(label)
        items.append({'patient_key':key,'split':split,'label':label,'status':'NOT_READY','blockers':issues})
    # This entry intentionally accepts the existing ROI inventory only. It does
    # not invent an automatic ROI->frozen token feature conversion or fit path.
    return {'schema':'MUI_LESION_TYPE_PREPARATION_V1','status':'NOT_READY','fit_executed':False,
            'cohort_sha256':sha_bytes(snapshot),'total_records':len(records),'not_ready_records':len(items),
            'classes':list(CLASSES),'representation':contract(),'items':items,
            'counts':[{'split':s,'label':l,'count':n} for (s,l),n in sorted(counts.items())],
            'source_class_confounding':all(len(labels)==1 for labels in source_classes.values()),
            'development_gaps':['no_same_representation_trusted_train_val_test_features',
                'new_encoder_extraction_not_authorized','real_linear_fit_not_authorized'],
            'final_acceptance_gaps':['source_class_confounding_requires_cross_source_multiclass_validation',
                'no_healthy_negative_or_ood_rejection_calibration','no_independent_lesion_level_type_validation',
                'reference_mask_assisted_does_not_validate_predicted_mask_pipeline'],
            'proposed_fit':{'model':'768_to_3_linear_softmax_cross_entropy','parameters':2307,
                'standardization':'NONE','optimizer':'FULL_BATCH_SGD','learning_rate':0.01,'weight_decay':0.0001,
                'epochs':200,'seed':20261101,'encoder_frozen':True,'train_only_optimization':True,
                'validation':'selection_only_no_gradient','test':'once_after_frozen_model_no_selection',
                'cpu_threads_max':4,'interop_threads':1,'timeout_seconds':300,'rss_stop_bytes':2*1024**3,
                'runtime_measured':False,'resource_budget_scope':'linear_fit_only_excludes_feature_extraction',
                'authorization_needed':['specific_eligible_case_feature_extraction_job',
                    'one_cpu_linear_fit_after_patient_split_and_evidence_gates'],
                'not_requested':['GPU','training_end_users','new_downloads','product_admission']},
            'type_status':'unknown','lesion_type_admission':False}



def read_pinned_json(path, expected_sha256):
    snapshot = bounded_snapshot(path, 2*1024**2)
    require(sha_bytes(snapshot) == expected_sha256, 'registry_or_manifest_file_sha')
    result = json.loads(snapshot)
    require(isinstance(result, dict), 'registry_or_manifest_schema')
    return result


def write_protocol_feature_file(path, packet, *, source_dataset, label):
    """Serialize explicitly artificial protocol data, never an extracted patient artifact."""
    pool_bound_features(packet, packet['identity'])
    require(type(label) is int and label in range(3) and source_dataset == 'PROTOCOL_FIXTURE', 'fixture_origin')
    metadata = {'schema':'MUI_TRAINING_TOKEN_FEATURES_V1','data_origin':'PROTOCOL_FIXTURE',
        'real_fit_allowed':False,'contract':contract(),'identity':packet['identity'],
        'lesion_indices_sha256':packet['lesion_indices_sha256'], 'source_dataset':source_dataset, 'label':label,
        'arrays_sha256':{'features':array_sha(packet['features']),'lesion_indices':array_sha(packet['lesion_indices'])}}
    payload = io.BytesIO()
    np.savez_compressed(payload, features=packet['features'], lesion_indices=packet['lesion_indices'],
        metadata_json=np.frombuffer(json.dumps(metadata,sort_keys=True).encode(),dtype=np.uint8))
    snapshot=payload.getvalue(); require(len(snapshot)<=8*1024**2,'snapshot_size')
    with Path(path).open('xb') as stream: stream.write(snapshot)
    return sha_bytes(snapshot)


def load_training_feature_file(path, *, expected_sha256, evidence):
    snapshot = bounded_snapshot(path, 8*1024**2)
    require(sha_bytes(snapshot) == expected_sha256, 'training_feature_file_sha')
    with zipfile.ZipFile(io.BytesIO(snapshot)) as archive:
        infos=archive.infolist()
        require(len(infos)==3 and {i.filename for i in infos}=={'features.npy','lesion_indices.npy','metadata_json.npy'}
            and all(0<i.file_size<=4*1024**2 and not i.flag_bits & 1 for i in infos), 'training_feature_archive_members')
    with np.load(io.BytesIO(snapshot),allow_pickle=False) as data:
        raw=data['metadata_json']
        require(raw.dtype==np.uint8 and raw.ndim==1 and len(raw)<=65536,'training_feature_metadata')
        metadata=json.loads(raw.tobytes())
        features,indices=data['features'].copy(),data['lesion_indices'].copy()
    require(metadata.get('schema')=='MUI_TRAINING_TOKEN_FEATURES_V1','training_feature_schema')
    # Real qualification needs an independently reviewed extraction receipt path.
    # This first bridge intentionally supports protocol fixtures only; renaming
    # artificial values or registry approval cannot create actual FIT_READY.
    require(metadata.get('data_origin')=='PROTOCOL_FIXTURE' and metadata.get('real_fit_allowed') is False
            and evidence.get('purpose')=='PROTOCOL_FIXTURE_ONLY'
            and metadata.get('source_dataset')==evidence.get('source_dataset')=='PROTOCOL_FIXTURE',
            'unverified_real_feature_approval')
    require(metadata['identity']==evidence.get('identity') and metadata.get('label')==evidence.get('label')
            and expected_sha256==evidence.get('artifact_sha256'),'registry_feature_identity_or_label')
    require(metadata.get('arrays_sha256')=={'features':array_sha(features),'lesion_indices':array_sha(indices)},
            'training_feature_array_digest')
    packet={'schema':'MUI_BOUND_LESION_TOKEN_PACKET_V1','contract':metadata['contract'],
        'identity':metadata['identity'],'features':features,'lesion_indices':indices,
        'lesion_indices_sha256':metadata['lesion_indices_sha256'],'usable_for_training':True,
        'data_role':'APPROVED_LESION_FEATURE_DEVELOPMENT','training_scope':'PROTOCOL_FIXTURE_ONLY',
        'real_fit_allowed':False,'external_artifact_sha256':expected_sha256}
    pool_bound_features(packet,evidence['identity'])
    return packet


def load_training_manifest(path, *, manifest_sha256, registry_path, registry_sha256, artifact_root=None):
    manifest=read_pinned_json(path,manifest_sha256)
    registry=read_pinned_json(registry_path,registry_sha256)
    require(manifest.get('schema')=='MUI_TYPE_FEATURE_MANIFEST_V1' and isinstance(manifest.get('records'),list)
            and registry.get('schema')=='MUI_TRUSTED_LESION_REGISTRY_V1'
            and registry.get('approval_scope')=='PROTOCOL_FIXTURE_ONLY'
            and isinstance(registry.get('entries'),dict),'unverified_real_registry_approval')
    root=Path(artifact_root or Path(path).parent).resolve();records=[];trusted={}
    for item in manifest['records']:
        evidence=registry['entries'].get(item['registry_key'])
        require(isinstance(evidence,dict),'registry_entry_missing')
        document_sha=evidence.get('evidence_document_sha256')
        require(isinstance(document_sha,str) and len(document_sha)==64
                and all(c in '0123456789abcdef' for c in document_sha),'evidence_document_digest_missing')
        identity=evidence.get('identity');checked_identity(identity)
        key=_patient_key(identity['patient_id'],evidence['source_dataset'])
        require(key not in NONTRAIN_VS_CASES|QUARANTINED_BRATS_EVAL_CASES,'sealed_or_unapproved_feature')
        require(evidence.get('purpose')=='PROTOCOL_FIXTURE_ONLY'
                and evidence.get('allowed_uses')==[item['split']]
                and item['split']==evidence.get('split'),'registry_use_or_split')
        feature_path=(Path(path).parent/item['path']).resolve()
        require(feature_path.is_relative_to(root),'feature_path_outside_root')
        packet=load_training_feature_file(feature_path,expected_sha256=item['artifact_sha256'],evidence=evidence)
        label_evidence={k:evidence[k] for k in ('scope','identity','label','source_pairing_verified',
                                            'geometry_admitted','artifact_sha256')}
        trusted[key+'::'+identity['lesion_id']]=label_evidence
        records.append({'packet':packet,'source_dataset':evidence['source_dataset'],'split':item['split'],
            'label':evidence['label'],'artifact_sha256':item['artifact_sha256'],
            'label_evidence_sha256':sha_bytes(json.dumps(label_evidence,sort_keys=True).encode())})
    result=validate_training_records(records,trusted)
    result.update(status='PROTOCOL_FILE_BRIDGE_PASSED_NOT_FIT_READY',protocol_fixture_records=len(records),
                  real_fit_allowed=False,real_trainable_features=0,registry_sha256=registry_sha256,
                  manifest_sha256=manifest_sha256)
    return records,result


def future_manifest_format():
    return {'manifest':{'schema':'MUI_TYPE_FEATURE_MANIFEST_V1','records':[
        {'path':'features/CASE-LESION.npz','artifact_sha256':'<externally-pinned-sha256>',
         'registry_key':'<patient-lesion-evidence-key>','split':'train|val|test'}]},
        'registry':{'schema':'MUI_TRUSTED_LESION_REGISTRY_V1','approval_scope':'PROTOCOL_FIXTURE_ONLY',
            'entries':{'<patient-lesion-evidence-key>':{
                'identity':{key:'<explicit-bound-value>' for key in sorted(IDENTITY_FIELDS)},
                'artifact_sha256':'<external-file-sha256>','evidence_document_sha256':'<original-evidence-sha256>',
                'source_dataset':'PROTOCOL_FIXTURE','label':'0|1|2','split':'train|val|test',
                'allowed_uses':['<one-matching-split>'],'purpose':'PROTOCOL_FIXTURE_ONLY',
                'scope':'LESION_LEVEL_PATHOLOGY','source_pairing_verified':True,'geometry_admitted':True}}},
        'trusted_registry_requirement':'Caller supplies and verifies independent registry SHA; self-claims are not authorization.',
        'real_feature_requirements':['reviewed patient/lesion pathology and source pairing evidence',
            'current accepted MR grid plus matching mask/source identity',
            'same frozen encoder/normalization/coverage and a bound monitored extraction receipt',
            'independent externally pinned registry and artifact bytes',
            'patient-disjoint three-class train/val/test; no sealed/development fixtures',
            'reviewed real-extraction provenance/schema extension before actual FIT_READY'],
        'current_real_fit_allowed':False}


def _json_sha(value):
    return sha_bytes(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode())


def real_development_candidate(evidence_refs):
    """Reuse the reviewed real reader; this admits a candidate, never training."""
    require(isinstance(evidence_refs, dict) and set(evidence_refs) == set(DEV_PINS), 'development_evidence_refs')
    for key, expected in DEV_PINS.items():
        ref = evidence_refs[key]
        require(isinstance(ref, dict) and set(ref) == {'path', 'sha256'} and isinstance(ref['path'], str)
                and ref['sha256'] == expected,
                'unreviewed_development_evidence')
        path = Path(ref['path'])
        require(not path.is_absolute() and '..' not in path.parts and not (ROOT/path).is_symlink()
                and (ROOT/path).resolve().is_relative_to(ROOT), 'development_evidence_path')
    report = read_pinned_json(ROOT/evidence_refs['report']['path'], DEV_PINS['report'])
    cohort = read_pinned_json(ROOT/evidence_refs['cohort']['path'], DEV_PINS['cohort'])
    rows = [r for r in cohort['records'] if r['patient_id'] == 'VS-SEG-004']
    require(len(rows) == 1 and rows[0]['split'] == 'train' and rows[0]['label'] == 0
            and rows[0]['source_dataset'] == 'TCIA_Vestibular_Schwannoma_SEG', 'development_cohort_binding')
    require(report.get('case') == 'VS-SEG-004' and report.get('origin') == 'REAL_FROZEN_ENCODER'
            and report.get('feature_file_sha256') == DEV_PINS['features']
            and report.get('execution_receipt_sha256') == DEV_PINS['receipt'], 'development_report_binding')
    from experiments import p5_expert_target_features as expert
    try:
        arrays, meta = expert.load_features(ROOT/evidence_refs['features']['path'], DEV_PINS['features'],
            ROOT/evidence_refs['receipt']['path'], DEV_PINS['receipt'], report['bindings'])
        packet = expert.bound_packet(arrays, meta)
    except (expert.FeatureRejected, expert.target.TargetRejected) as exc:
        raise TypeProtocolRejected('development_real_feature_binding_rejected') from exc
    pooled = pool_bound_features(packet, packet['identity'])
    return {'schema': 'MUI_REAL_DEVELOPMENT_CANDIDATE_V1', 'origin': 'REAL_FROZEN_ENCODER',
        'purpose': 'DEV_TRAIN_CANDIDATE_NOT_FIT_READY', 'identity': packet['identity'], 'contract': contract(),
        'source_dataset': rows[0]['source_dataset'], 'split': 'train', 'label': 0,
        'label_name': CLASSES[0], 'label_tier': meta['source_label_tier'],
        'reference_condition': 'EXPERT_REFERENCE_MASK_ASSISTED', 'evidence_refs': evidence_refs,
        'pooled_feature_sha256': array_sha(pooled), 'usable_for_training': False, 'real_fit_allowed': False,
        'pathology_confirmed_for_region': False, 'lesion_type_admission': False,
        'type_status': 'unknown', 'label_is_prediction': False}


def validate_development_candidates(candidates):
    require(isinstance(candidates, list) and 0 < len(candidates) <= 128, 'development_candidate_count')
    patients = {}; lesions = set()
    for row in candidates:
        checked_identity(row['identity'])
        try: key = _patient_key(row['identity']['patient_id'], row['source_dataset'])
        except ValueError as exc: raise TypeProtocolRejected('development_source_alias') from exc
        require(key not in NONTRAIN_VS_CASES | QUARANTINED_BRATS_EVAL_CASES, 'development_sealed_case')
        require(row['split'] in ('train', 'val'), 'development_split')
        require(patients.get(key, row['split']) == row['split'], 'development_patient_cross_split')
        patients[key] = row['split']
        lesion = key+'::'+row['identity']['lesion_id']
        require(lesion not in lesions, 'development_duplicate_lesion'); lesions.add(lesion)
    for row in candidates:
        require(row == real_development_candidate(row['evidence_refs']), 'development_candidate_changed')
    return candidates


def _publish_checked(path, payload, validator):
    """Stage, validate, then publish exclusively. Corruption never becomes final."""
    path = Path(path); require(not path.exists() and not path.is_symlink(), 'publication_exists')
    require(isinstance(payload, bytes) and 0 < len(payload) <= 1024**2, 'publication_snapshot_limit')
    fd, name = tempfile.mkstemp(prefix='.'+path.name+'-', suffix='.pending', dir=path.parent)
    pending = Path(name); pin = sha_bytes(payload); published = False
    try:
        with os.fdopen(fd, 'wb') as stream: stream.write(payload)
        validator(pending, pin)
        os.link(pending, path)
        published = True
        validator(path, pin)
    except BaseException:
        if published and path.exists() and path.samefile(pending): path.unlink()
        raise
    finally: pending.unlink(missing_ok=True)
    return pin


def save_development_manifest(path, candidates):
    validate_development_candidates(candidates)
    value = {'schema': 'MUI_REAL_DEVELOPMENT_MANIFEST_V1', 'contract': contract(),
             'scope': 'CANDIDATES_NOT_TRAINING_APPROVAL', 'candidates': candidates}
    payload = json.dumps(value, sort_keys=True, allow_nan=False).encode()
    return _publish_checked(path, payload, lambda p, pin: load_development_manifest(p, expected_sha256=pin))


def load_development_manifest(path, *, expected_sha256):
    value = read_pinned_json(path, expected_sha256)
    require(set(value) == {'schema', 'contract', 'scope', 'candidates'}
            and value.get('schema') == 'MUI_REAL_DEVELOPMENT_MANIFEST_V1' and value.get('contract') == contract()
            and value.get('scope') == 'CANDIDATES_NOT_TRAINING_APPROVAL', 'development_manifest_contract')
    validate_development_candidates(value['candidates'])
    return value


def prepare_development_fit_request(path, *, expected_sha256, claim_generalization=False):
    value = load_development_manifest(path, expected_sha256=expected_sha256)
    rows = value['candidates']; sources = defaultdict(set)
    for row in rows: sources[row['source_dataset']].add(row['label'])
    confounded = all(len(labels) == 1 for labels in sources.values())
    require(not claim_generalization or not confounded, 'source_only_is_not_generalization')
    return {'schema': 'MUI_DEVELOPMENT_FIT_PREPARATION_V1', 'status': 'NOT_READY', 'executable': False,
        'manifest_sha256': expected_sha256, 'contract': contract(),
        'patients': [{'patient_id': r['identity']['patient_id'], 'lesion_id': r['identity']['lesion_id'],
                      'split': r['split'], 'label': r['label'], 'label_tier': r['label_tier'],
                      'reference_condition': r['reference_condition']} for r in rows],
        'source_class_confounding': confounded, 'independent_test_patients': 0,
        'fit_prerequisites_missing': ['only_one_class_real_candidates', 'clinical_development_training_scope_not_approved',
            'MEN_current_region_and_ReMIND_source_pairing_missing', 'no_three_class_validation_split',
            'real_fitting_executor_and_specific_authorization_missing'],
        'final_acceptance_gaps': ['cross_source_independent_test', 'healthy_negative_and_OOD',
                                 'predicted_mask_joint_validation', 'calibration_and_unknown_rejection'],
        'proposed_resources': {'cpu_threads_max': 4, 'interop_threads': 1, 'seconds': 300,
            'sampled_rss_stop_bytes': 2*1024**3, 'encoder_forwards': 0, 'GPU': False, 'retries': 0,
            'scope': 'fit_only_excludes_feature_extraction', 'measured': False},
        'stop_conditions': ['case_or_identity_changes', 'source_or_split_leakage', 'resource_stop',
                            'missing_specific_run_authorization'],
        'authorization_reference': None, 'execution_argv': None, 'fit_runs': 0,
        'real_fit_allowed': False, 'lesion_type_admission': False, 'type_status': 'unknown'}


def inspect_fit_envelope(model, *, expected_manifest_sha256, expected_split_sha256,
                         receipt_path=None, receipt_sha256=None):
    """Structural/receipt consistency is not attestation of a real training event."""
    meta = model['metadata']
    require(isinstance(meta, dict) and set(meta) == {'schema', 'contract', 'origin', 'declared_trained',
            'data_manifest_sha256', 'patient_split_sha256', 'training_receipt_sha256', 'arrays_sha256'}
            and meta.get('schema') == 'MUI_RESEARCH_FIT_ENVELOPE_V1'
            and meta.get('contract') == contract(), 'fit_envelope_contract')
    require(meta.get('data_manifest_sha256') == expected_manifest_sha256
            and meta.get('patient_split_sha256') == expected_split_sha256
            and all(isinstance(s, str) and len(s) == 64 and set(s) <= set('0123456789abcdef')
                    for s in (expected_manifest_sha256, expected_split_sha256)), 'fit_envelope_data_binding')
    for name, shape in (('weight', (3, 768)), ('bias', (3,))):
        a = model[name]
        require(isinstance(a, np.ndarray) and a.shape == shape and a.dtype == np.float32
                and np.isfinite(a).all(), 'fit_envelope_array')
    require(meta.get('arrays_sha256') == {k: array_sha(model[k]) for k in ('weight', 'bias')}, 'fit_envelope_array_sha')
    origin = meta.get('origin'); consistent = False
    if origin == 'PROTOCOL_FIXTURE':
        require(meta.get('declared_trained') is False and meta.get('training_receipt_sha256') is None
                and receipt_path is None and receipt_sha256 is None, 'protocol_cannot_claim_fit')
    else:
        require(origin == 'REAL_RESEARCH_FIT_CLAIM' and meta.get('declared_trained') is True
                and receipt_path is not None and receipt_sha256 is not None
                and meta.get('training_receipt_sha256') == receipt_sha256, 'fit_receipt_missing')
        receipt = read_pinned_json(receipt_path, receipt_sha256)
        require(receipt.get('schema') == 'MUI_CPU_FIT_RECEIPT_V1' and receipt.get('origin') == 'REAL_CPU_FIT'
                and receipt.get('status') == 'COMPLETED' and receipt.get('fit_runs') == 1
                and receipt.get('data_manifest_sha256') == expected_manifest_sha256
                and receipt.get('patient_split_sha256') == expected_split_sha256
                and receipt.get('contract') == contract() and receipt.get('arrays_sha256') == meta['arrays_sha256'],
                'fit_receipt_binding')
        consistent = True
    return {'structure_valid': True, 'training_receipt_consistent': consistent,
        'training_event_attested': False, 'trained_verified': False, 'research_execution_admitted': False,
        'product_admitted': False, 'type_status': 'unknown',
        'missing': 'reviewed actual run attestation, dataset qualification and separate execution admission'}


def load_fit_envelope(path, *, expected_sha256, expected_manifest_sha256, expected_split_sha256,
                      receipt_path=None, receipt_sha256=None):
    raw = bounded_snapshot(path, 1024**2); require(sha_bytes(raw) == expected_sha256, 'fit_envelope_file_sha')
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        infos = archive.infolist()
        require(len(infos) == 3 and {i.filename for i in infos} == {'weight.npy', 'bias.npy', 'metadata_json.npy'}
                and all(0 < i.file_size <= 65536 and not i.flag_bits & 1
                        and i.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for i in infos),
                'fit_envelope_members')
        for info in infos:
            with archive.open(info) as stream:
                try:
                    version = np.lib.format.read_magic(stream)
                    require(version in ((1, 0), (2, 0)), 'fit_envelope_npy_version')
                    reader = np.lib.format.read_array_header_1_0 if version == (1, 0) else np.lib.format.read_array_header_2_0
                    shape, fortran, dtype = reader(stream, max_header_size=8192)
                except (ValueError, EOFError, TypeError) as exc:
                    raise TypeProtocolRejected('fit_envelope_npy_header') from exc
                require(fortran is False, 'fit_envelope_npy_fortran')
                if info.filename == 'metadata_json.npy':
                    require(dtype == np.dtype('uint8') and len(shape) == 1 and 0 < shape[0] <= 32768,
                            'fit_envelope_npy_metadata')
                else:
                    expected = (3, 768) if info.filename == 'weight.npy' else (3,)
                    require(shape == expected and dtype == np.dtype('float32'), 'fit_envelope_npy_array')
                count = 1
                for size in shape: count *= size
                require(stream.tell()+count*dtype.itemsize == info.file_size, 'fit_envelope_npy_payload_length')
    with np.load(io.BytesIO(raw), allow_pickle=False) as data:
        encoded = data['metadata_json']
        require(encoded.dtype == np.uint8 and encoded.ndim == 1 and len(encoded) <= 32768, 'fit_envelope_metadata')
        result = {k: data[k].copy() for k in ('weight', 'bias')}; result['metadata'] = json.loads(encoded.tobytes())
    result['inspection'] = inspect_fit_envelope(result, expected_manifest_sha256=expected_manifest_sha256,
        expected_split_sha256=expected_split_sha256, receipt_path=receipt_path, receipt_sha256=receipt_sha256)
    for key in ('weight', 'bias'): result[key].setflags(write=False)
    return result


def save_fit_envelope(path, model, *, expected_manifest_sha256, expected_split_sha256,
                      receipt_path=None, receipt_sha256=None):
    inspect_fit_envelope(model, expected_manifest_sha256=expected_manifest_sha256,
        expected_split_sha256=expected_split_sha256, receipt_path=receipt_path, receipt_sha256=receipt_sha256)
    stream = io.BytesIO()
    np.savez_compressed(stream, weight=model['weight'], bias=model['bias'], metadata_json=np.frombuffer(
        json.dumps(model['metadata'], sort_keys=True, allow_nan=False).encode(), dtype=np.uint8))
    return _publish_checked(path, stream.getvalue(), lambda p, pin: load_fit_envelope(p, expected_sha256=pin,
        expected_manifest_sha256=expected_manifest_sha256, expected_split_sha256=expected_split_sha256,
        receipt_path=receipt_path, receipt_sha256=receipt_sha256))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--prepare-only',action='store_true',required=True)
    p.add_argument('--cohort',type=Path,required=True); p.add_argument('--output',type=Path,required=True)
    args=p.parse_args(); require(not args.output.parent.exists(), 'output_directory_exists')
    report=prepare_only(args.cohort)
    args.output.parent.mkdir()
    with args.output.open('x') as f: json.dump(report,f,ensure_ascii=False,indent=2,allow_nan=False)
    print(json.dumps({k:report[k] for k in ('status','total_records','not_ready_records','fit_executed','type_status')}))
    return 1


if __name__=='__main__':
    raise SystemExit(main())
