"""Case/object-bound author evidence for three VS target aliases; no image work.

The old TV-only qualifier is unchanged. Original JSON structure roles and RTSS
interpolated contours are different evidence/reference versions, never equal masks.
"""
from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for folder in (str(ROOT), str(ROOT/'experiments')):
    if folder not in sys.path: sys.path.insert(0, folder)

import p5_expert_target_input as target

from p5_classification_dataset import NONTRAIN_VS_CASES, QUARANTINED_BRATS_EVAL_CASES, _patient_key

REPO = 'KCL-BMEIS/VS_Seg'
COMMIT = '33410a2d44e3f57b4df1c3ed005e6d40c0824aa6'
CODE_PATH = 'preprocessing/createBIDSdataset/data_conversion_BIDS.py'
CODE_BLOB = '9b29bf99ced7bfc6a71834a18f6512e8b7910bce'
CODE_SHA = 'bdb2d7d2ede58a9d143d0ac909821fe97c934c7ee7c52e0f469d791098da0284'
ORIGINAL_REGISTRY_SHA = '0821417561cb13d4d1ed2e3842de50f7fa951552d7b191cd70392a62b1387457'
CASES = {
    '008': ('tumour', 'bbfb41af70c149381059c46d0e46a985bcf74cf9', '5f2f77f8e619852bbef13d363005a89100b2867ec3a182d2c82a2e0894e73234'),
    '015': ('AN', 'dd21997369807e6403b4fb243e7a1f522f8007f8', '8b69f58ece08efb6643ad3628e4f129071c42fb4141417cb3d9eb9d4f5cf8cdb'),
    '017': ('an', '8e5f161ec38be6c44a0081ffd816a20e47f9d786', '1ee176b20c15b8266368674e3f68bddac0acc6d24f6fe03aaff6a2dc20476d5f'),
}
PKG_SCHEMA = 'MUI_VS_AUTHOR_FIRST_TARGET_SOURCE_PACKAGE_V1'
REGISTRY_SCHEMA = 'MUI_GRADED_TARGET_LABEL_WITH_AUTHOR_ALIASES_V2'
BASIS = 'AUTHOR_FIRST_STRUCTURE_TUMOUR_WITH_EXPLICIT_CASE_MR_RTSS_LINKS'
FLAGS = ('pathology_confirmed_for_region', 'usable_for_training', 'real_fit_allowed',
         'lesion_type_admission', 'product_execution_admission', 'model_execution_allowed')


class AliasRejected(ValueError):
    pass


def require(ok, code):
    if not ok: raise AliasRejected(code)


def metadata_path(case):
    return f'preprocessing/createBIDSdataset/VS-SEG-BIDS-nonifti/sourcedata/contours/sub-{case}/anat/sub-{case}_contours_space-individual_T1w.json'


def git_blob(raw):
    return hashlib.sha1(b'blob '+str(len(raw)).encode()+b'\0'+raw).hexdigest()


def first_metadata(excerpt):
    """Parse only the returned first six lines; do not invent the unseen JSON."""
    lines = excerpt.splitlines()
    require(len(lines) == 6 and lines[0].strip() == '[' and lines[1].strip() == '{', 'first_structure_position')
    keys = ('PatientID', 'MR_SeriesInstanceUID', 'RTSTRUCT_SOPInstanceUID', 'structure_name')
    result = {}
    for key, line in zip(keys, lines[2:], strict=True):
        value = json.loads('{'+line.strip().removesuffix(',')+'}')
        require(list(value) == [key] and isinstance(value[key], str) and bool(value[key]), 'first_metadata_fields')
        result[key] = value[key]
    return result


def source_roles(code):
    tree = ast.parse(code)
    functions = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    require({'create_segments_from_structure_contour_list', 'save_labelmaps_from_planar_contour',
             'createBIDSPath'} <= set(functions), 'author_functions_missing')
    create = functions['create_segments_from_structure_contour_list']
    require(any(isinstance(n, ast.For) and isinstance(n.iter, ast.Call) and isinstance(n.iter.func, ast.Name)
        and n.iter.func.id == 'enumerate' and len(n.iter.args) == 1 and isinstance(n.iter.args[0], ast.Name)
        and n.iter.args[0].id == 'structure_contour_list' for n in ast.walk(create)), 'author_structure_order')
    save = functions['save_labelmaps_from_planar_contour']
    require(any(isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and n.value.value == 1
        and any(isinstance(t, ast.Name) and t.id == 'nb_structures' for t in n.targets) for n in ast.walk(save)), 'author_first_count')
    require(any(isinstance(n, ast.For) and isinstance(n.target, ast.Name) and n.target.id == 'segmentIndex'
        and isinstance(n.iter, ast.Call) and isinstance(n.iter.func, ast.Name) and n.iter.func.id == 'range'
        and len(n.iter.args) == 2 and isinstance(n.iter.args[0], ast.Constant) and n.iter.args[0].value == 0
        and isinstance(n.iter.args[1], ast.Name) and n.iter.args[1].id == 'nb_structures' for n in ast.walk(save)), 'author_first_index')
    require('# only export the first structure, the tumour' in code, 'author_tumour_role_missing')
    return {'role': 'tumour', 'json_structure_index': 0, 'json_order_preserved': True,
            'scope': 'AUTHOR_STATIC_SOURCE_NOT_EXECUTED_NOT_CASE_EXPORT_RECEIPT'}


def decode_package(package, pin, *, protocol_simulation=False, source_snapshot=None):
    require(package.get('schema') == PKG_SCHEMA and package.get('repository') == REPO
            and package.get('commit') == COMMIT, 'author_repository_or_version')
    simulation = package.get('evidence_origin') == 'PROTOCOL_FIXTURE'
    require(simulation == protocol_simulation, 'protocol_source_cannot_qualify_real')
    if not simulation:
        require(isinstance(source_snapshot, bytes) and len(source_snapshot) <= 1024**2
                and target.sha(source_snapshot) == pin and json.loads(source_snapshot) == package,
                'author_source_snapshot_required')
    code = package['code']; raw = code['text'].encode()
    require(code['path'] == CODE_PATH and git_blob(raw) == code['api_blob_sha1'], 'author_code_blob')
    if not simulation:
        require(code['api_blob_sha1'] == CODE_BLOB and target.sha(raw) == CODE_SHA, 'unreviewed_author_code')
    role = source_roles(code['text'])
    metadata = package['metadata']
    require(isinstance(metadata, list) and len(metadata) == 3 and sorted(v['id'] for v in metadata) == sorted(CASES), 'fixed_three_metadata')
    parsed = {}
    for item in metadata:
        case = item['id']; name, blob, excerpt_sha = CASES[case]
        require(item['repository'] == REPO and item['commit'] == COMMIT and item['path'] == metadata_path(case)
                and item['start_line'] == 1 and item['end_line'] == 6, 'metadata_provenance_or_range')
        if not simulation:
            require(item['api_blob_sha1'] == blob and target.sha(item['excerpt'].encode()) == excerpt_sha, 'metadata_blob_or_excerpt_sha')
        fields = first_metadata(item['excerpt'])
        require(fields['PatientID'] == 'VS-SEG-'+case and fields['structure_name'] == name, 'metadata_case_or_original_name')
        parsed['VS-SEG-'+case] = dict(fields, excerpt_sha256=target.sha(item['excerpt'].encode()),
            api_blob_sha1=item['api_blob_sha1'], path=item['path'], structure_index=0)
    return {'package_sha256': pin, 'parsed': parsed, 'role': role, 'protocol_simulation': simulation,
            'code_sha256': target.sha(raw), 'code_blob_sha1': code['api_blob_sha1'],
            'source_package': copy.deepcopy(package), 'source_snapshot': source_snapshot}


def load_package(path, pin, *, protocol_simulation=False):
    raw = target.snapshot(path, pin, 1024**2)
    package = json.loads(raw)
    return decode_package(package, pin, protocol_simulation=protocol_simulation, source_snapshot=raw)


def make_entry(witness, proof):
    return {'tier': target.TIER, 'bindings': copy.deepcopy(witness),
        'evidence': {'paper': target.PAPER, 'source_note_sha256': target.SOURCE_NOTE_SHA,
            'inputs_sha256': target.INPUT_SHA, 'basis': BASIS, 'author_package_sha256': proof['package_sha256'],
            'author_metadata': copy.deepcopy(proof['parsed'][witness['patient_id']]),
            'author_role': proof['role'], 'author_code_sha256': proof['code_sha256']},
        **{k: False for k in FLAGS}, 'type_status': 'unknown', 'postoperative_status': 'CASE_LEVEL_UNKNOWN',
        'reference_versions_equal': False}


def qualify_alias(entry, witness, headers, rt, proof, *, original_registry_snapshot=None):
    require(proof == decode_package(proof['source_package'], proof['package_sha256'],
            protocol_simulation=proof['protocol_simulation'], source_snapshot=proof['source_snapshot']),
            'author_proof_changed_after_decode')
    patient = witness['patient_id']; source = witness['source_dataset']; key = _patient_key(patient, source)
    require(key not in NONTRAIN_VS_CASES | QUARANTINED_BRATS_EVAL_CASES, 'sealed_or_quarantined_patient')
    require(isinstance(original_registry_snapshot, bytes) and 0 < len(original_registry_snapshot) <= 2*1024**2,
            'trusted_original_registry_required')
    if not proof['protocol_simulation']:
        require(target.sha(original_registry_snapshot) == ORIGINAL_REGISTRY_SHA, 'original_registry_snapshot_sha')
    original = json.loads(original_registry_snapshot)
    require(original.get('schema') == target.LABEL_SCHEMA and (not proof['protocol_simulation']
            or original.get('evidence_origin') == 'PROTOCOL_FIXTURE'), 'original_registry_snapshot_scope')
    require(original['entries'][patient]['bindings'] == witness, 'trusted_original_witness_changed')
    require(patient in proof['parsed'] and patient in {'VS-SEG-'+v for v in CASES}
            and source == 'TCIA_Vestibular_Schwannoma_SEG' and witness['split'] in ('train', 'validation'), 'fixed_vs_case_source')
    meta = proof['parsed'][patient]
    require(entry == make_entry(witness, proof), 'entry_scope_or_label_evidence_changed')
    require(witness['target_roi_number'] == 1 and witness['target_roi_name'] == meta['structure_name']
            and meta['structure_index'] == 0 and proof['role']['json_structure_index'] == 0, 'first_roi_identity')
    require(str(rt.PatientID) == patient and str(rt.SOPInstanceUID) == meta['RTSTRUCT_SOPInstanceUID']
            and all(str(d.PatientID) == patient and str(d.SeriesInstanceUID) == meta['MR_SeriesInstanceUID'] for d in headers),
            'author_case_mr_rtss_object_link')
    rebuilt = target.bind_headers(headers, rt, patient, meta['structure_name'])
    require(all(witness.get(k) == v for k, v in rebuilt.items()), 'actual_source_witness_changed')
    simulation = proof['protocol_simulation']
    return {'status': 'PROTOCOL_SIMULATION_SOURCE_LINK_PASS' if simulation else 'DEVELOPER_COMPONENT_SOURCE_LINK_VERIFIED',
        'tier': target.TIER, 'basis': BASIS, 'patient_id': patient, 'json_structure_index': 0,
        'original_roi_number': 1, 'original_roi_name': meta['structure_name'],
        'source_witness_sha256': target.jd(witness), 'author_package_sha256': proof['package_sha256'],
        'development_component_qualified': not simulation, 'evidence_origin': 'PROTOCOL_FIXTURE' if simulation else 'GITHUB_AUTHOR_METADATA',
        'type_status': 'unknown', **{k: False for k in FLAGS}, 'reference_versions_equal': False}


def build_proposal(inputs, inputs_pin, registry_path, registry_pin, author_path, author_pin, output):
    require(inputs_pin == target.INPUT_SHA and registry_pin == ORIGINAL_REGISTRY_SHA, 'original_external_pins')
    require(not output.parent.exists(), 'proposal_output_exists')
    manifest, index = target.source_inputs(inputs, inputs_pin)
    original_snapshot = target.snapshot(registry_path, registry_pin, 2*1024**2)
    original = json.loads(original_snapshot)
    require(original['schema'] == target.LABEL_SCHEMA and original['scope'] ==
            'DEVELOPER_LABEL_COMPONENT_NOT_TRAINING_OR_PRODUCT_APPROVAL', 'original_registry_scope')
    require(len(manifest['records']) == len(original['entries']) == 45
            and set(original['entries']) == {r['patient_id'] for r in manifest['records']}, 'fixed_45_registry')
    from p5_lesion_type_head import read_pinned_json
    cohort_path = ROOT/'Annotation_Projects/classification-prototype-45/cohort.json'
    cohort = read_pinned_json(cohort_path, '616f3ba2bbeedaf50d7f8ee27c4dd453eea32436111a1849195a2fdb2473c218')
    require({(r['patient_id'], r['split'], r['target_label']) for r in manifest['records']} ==
            {(r['patient_id'], r['split'], r['label']) for r in cohort['records']}, 'fixed_patient_split_label')
    proof = load_package(author_path, author_pin)
    updated = copy.deepcopy(original); updated['schema'] = REGISTRY_SCHEMA
    updated.update(original_registry_sha256=registry_pin, author_package_sha256=author_pin,
        proposal_only=True, model_execution_allowed=False)
    qualifications = []; frames = 0
    for case in sorted(CASES):
        patient = 'VS-SEG-'+case
        record = next(r for r in manifest['records'] if r['patient_id'] == patient)
        require(original['entries'][patient]['tier'] == 'CASE_LEVEL_CLASS_ONLY', 'original_alias_state_changed')
        witness, headers, rt, _ = target.header_witness(record, index)
        require(witness == original['entries'][patient]['bindings'], 'trusted_original_witness_changed')
        entry = make_entry(witness, proof)
        qualified = qualify_alias(entry, witness, headers, rt, proof, original_registry_snapshot=original_snapshot)
        require(qualified['development_component_qualified'] is True, 'real_source_not_qualified')
        updated['entries'][patient] = entry; qualifications.append(qualified); frames += len(headers)
    changed = sorted(k for k in original['entries'] if original['entries'][k] != updated['entries'][k])
    require(changed == ['VS-SEG-'+v for v in sorted(CASES)], 'registry_scope_changed')
    output.parent.mkdir()
    raw = json.dumps(updated, sort_keys=True, indent=2, allow_nan=False).encode()
    with output.open('xb') as stream: stream.write(raw)
    registry_sha = target.sha(raw)
    require(target.json_pin(output, registry_sha) == updated, 'registry_roundtrip_changed')
    report = {'status': 'AUTHOR_ALIAS_REGISTRY_PROPOSED_NOT_EXECUTION_APPROVAL', 'new_registry_sha256': registry_sha,
        'author_package_sha256': author_pin, 'original_registry_sha256': registry_pin,
        'qualifications': qualifications, 'changed_cases': changed, 'total_cases': 45,
        'unchanged_entries': 42, 'vs_expert_developer_components': 15, 'other_case_level_components': 30,
        'actual_source_header_frames': frames, 'original_json_coordinate_payload_requested': False,
        'mr_pixels_decoded': 0, 'rasterizations': 0, 'preprocessing_runs': 0,
        'encoder_constructed': False, 'weight_loads': 0, 'encoder_forwards': 0, 'fit_runs': 0,
        'real_three_class_fit_ready': False, 'lesion_type_admission': False,
        'original_patient_splits_labels_sha256': target.jd(sorted((r['patient_id'], r['split'], r['target_label']) for r in manifest['records'])),
        'implementation_sha256': {n: target.sha((ROOT/n).read_bytes()) for n in (
            'experiments/p5_vs_target_alias_evidence.py', 'tests/test_p5_vs_target_alias_evidence.py')}}
    with (output.parent/'report.json').open('x') as stream: json.dump(report, stream, indent=2, allow_nan=False)
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--propose-registry-only', action='store_true', required=True)
    p.add_argument('--inputs', type=Path, required=True); p.add_argument('--inputs-sha256', required=True)
    p.add_argument('--original-registry', type=Path, required=True); p.add_argument('--original-registry-sha256', required=True)
    p.add_argument('--author-package', type=Path, required=True); p.add_argument('--author-package-sha256', required=True)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    result = build_proposal(a.inputs, a.inputs_sha256, a.original_registry, a.original_registry_sha256,
                            a.author_package, a.author_package_sha256, a.output)
    print(json.dumps({k: result[k] for k in ('status', 'changed_cases', 'new_registry_sha256', 'encoder_forwards')}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
