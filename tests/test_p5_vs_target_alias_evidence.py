"""Protocol fixtures only; no original image, contour payload or model execution."""
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_p5_expert_target_input import source_fixture

from experiments import p5_vs_target_alias_evidence as alias

CODE = '''def create_segments_from_structure_contour_list(node, structure_contour_list):
    for i, struc in enumerate(structure_contour_list):
        pass
def save_labelmaps_from_planar_contour(node, ref, path):
    # only export the first structure, the tumour
    nb_structures = 1
    for segmentIndex in range(0, nb_structures):
        pass
def createBIDSPath(case):
    pass
'''


def package():
    metadata = []
    for case, (name, _, _) in alias.CASES.items():
        values = {'PatientID': 'VS-SEG-'+case, 'MR_SeriesInstanceUID': '1.2.2',
                  'RTSTRUCT_SOPInstanceUID': '1.2.21', 'structure_name': name}
        excerpt = '[\n {\n'+'\n'.join('  '+json.dumps(k)+': '+json.dumps(v)+',' for k, v in values.items())
        metadata.append({'id': case, 'repository': alias.REPO, 'commit': alias.COMMIT,
            'path': alias.metadata_path(case), 'start_line': 1, 'end_line': 6,
            'api_blob_sha1': 'a'*40, 'excerpt': excerpt})
    return {'schema': alias.PKG_SCHEMA, 'repository': alias.REPO, 'commit': alias.COMMIT,
        'evidence_origin': 'PROTOCOL_FIXTURE', 'metadata': metadata,
        'code': {'path': alias.CODE_PATH, 'api_blob_sha1': alias.git_blob(CODE.encode()), 'text': CODE}}


def fixture(case='015'):
    series, rt, _, _ = source_fixture()
    patient = 'VS-SEG-'+case; name = alias.CASES[case][0]
    for d in series.datasets: d.PatientID = patient
    rt.PatientID = patient; rt.StructureSetROISequence[0].ROIName = name
    witness = alias.target.bind_headers(series.datasets, rt, patient, name)
    witness.update(patient_id=patient, source_dataset='TCIA_Vestibular_Schwannoma_SEG', split='train' if case=='008' else 'validation',
        mr_archive_sha256='a'*64, rtss_sha256='b'*64, mr_members_sha256='c'*64,
        reference_spec_version=alias.target.RASTER)
    body = package(); raw = json.dumps(body).encode()
    proof = alias.decode_package(body, alias.target.sha(raw), protocol_simulation=True)
    entry = alias.make_entry(witness, proof)
    original=json.dumps({'schema':alias.target.LABEL_SCHEMA,'evidence_origin':'PROTOCOL_FIXTURE',
        'entries':{patient:{'bindings':copy.deepcopy(witness)}}}).encode()
    return witness, series.datasets, rt, proof, entry, original


class TargetAliasEvidenceTests(unittest.TestCase):
    def test_all_three_simulated_source_links_and_unchanged_old_gate(self):
        for case in alias.CASES:
            w, headers, rt, proof, entry, original = fixture(case)
            result = alias.qualify_alias(entry, w, headers, rt, proof, original_registry_snapshot=original)
            self.assertEqual(result['status'], 'PROTOCOL_SIMULATION_SOURCE_LINK_PASS')
            self.assertFalse(result['development_component_qualified'])
            self.assertEqual(result['original_roi_name'], alias.CASES[case][0])
            self.assertEqual(result['type_status'], 'unknown'); self.assertFalse(result['reference_versions_equal'])
            for flag in alias.FLAGS: self.assertFalse(result[flag])
            with self.assertRaises(alias.target.TargetRejected): alias.target.qualify_label(entry, w)

    def test_protocol_package_cannot_be_used_as_real_source_or_changed_proof(self):
        body = package()
        with self.assertRaisesRegex(alias.AliasRejected, 'protocol_source'):
            alias.decode_package(body, 'a'*64)
        w, headers, rt, proof, entry, original = fixture()
        proof['protocol_simulation'] = False
        with self.assertRaises(alias.AliasRejected): alias.qualify_alias(entry, w, headers, rt, proof, original_registry_snapshot=original)
        # Removing the fixture marker does not authenticate synthetic source code.
        body.pop('evidence_origin')
        raw=json.dumps(body).encode()
        with self.assertRaisesRegex(alias.AliasRejected, 'unreviewed_author_code'):
            alias.decode_package(body, alias.target.sha(raw), source_snapshot=raw)

    def test_metadata_order_range_repository_version_path_and_first_role(self):
        for mode in ('repo','commit','path','range','case','name','position','code_blob','missing','code_role'):
            body = package(); m = body['metadata'][0]
            if mode == 'repo': body['repository'] = 'another/repo'
            elif mode == 'commit': body['commit'] = '0'*40
            elif mode == 'path': m['path'] = m['path'].replace('008', '093')
            elif mode == 'range': m['start_line'] = 2
            elif mode == 'case': m['excerpt'] = m['excerpt'].replace('VS-SEG-008','VS-SEG-093')
            elif mode == 'name': m['excerpt'] = m['excerpt'].replace('tumour','cochlea')
            elif mode == 'position': m['excerpt'] = '\n'.join(m['excerpt'].splitlines()[1:])
            elif mode == 'code_blob': body['code']['api_blob_sha1'] = '0'*40
            elif mode == 'missing': body['metadata'].pop()
            else:
                body['code']['text'] = CODE.replace('nb_structures = 1', 'nb_structures = 2')
                body['code']['api_blob_sha1'] = alias.git_blob(body['code']['text'].encode())
            with self.subTest(mode=mode), self.assertRaises((ValueError, KeyError)):
                alias.decode_package(body, 'a'*64, protocol_simulation=True)

    def test_real_metadata_blob_and_excerpt_pins_are_both_required(self):
        # Patch only the static code pin for explicit fixture testing of the next
        # gate; the synthetic patient metadata never passes the real SHA gate.
        body = package(); body.pop('evidence_origin')
        with patch.object(alias,'CODE_BLOB',body['code']['api_blob_sha1']), \
             patch.object(alias,'CODE_SHA',alias.target.sha(CODE.encode())):
            raw=json.dumps(body).encode()
            with self.assertRaisesRegex(alias.AliasRejected, 'metadata_blob_or_excerpt_sha'):
                alias.decode_package(body,alias.target.sha(raw),source_snapshot=raw)
            body['metadata'][0]['api_blob_sha1'] = alias.CASES['008'][1]
            raw=json.dumps(body).encode()
            with self.assertRaisesRegex(alias.AliasRejected, 'metadata_blob_or_excerpt_sha'):
                alias.decode_package(body,alias.target.sha(raw),source_snapshot=raw)

    def test_same_shape_wrong_patient_series_rtss_roi_frame_or_witness(self):
        for mode in ('patient','series','rtss','roi_number','rename_TV','frame','witness','nonfirst'):
            w, headers, rt, proof, entry, original = fixture()
            if mode == 'patient': rt.PatientID = 'VS-SEG-008'
            elif mode == 'series': headers[0].SeriesInstanceUID = '1.2.999'
            elif mode == 'rtss': rt.SOPInstanceUID = '1.2.999'
            elif mode == 'roi_number': rt.StructureSetROISequence[0].ROINumber = 2
            elif mode == 'rename_TV': rt.StructureSetROISequence[0].ROIName = 'TV'
            elif mode == 'frame': headers[0].FrameOfReferenceUID = '1.2.999'
            elif mode == 'witness': w['source_header_geometry_sha256'] = '0'*64
            else: proof['parsed']['VS-SEG-015']['structure_index'] = 1
            with self.subTest(mode=mode), self.assertRaises((ValueError, KeyError)):
                alias.qualify_alias(entry, w, headers, rt, proof, original_registry_snapshot=original)

    def test_unearned_qualification_flags_and_source_class_never_pass(self):
        for mode in (*alias.FLAGS,'tier','type_status','source','ReMIND','unknown_alias'):
            w, headers, rt, proof, entry, original = fixture()
            if mode in alias.FLAGS: entry[mode] = True
            elif mode == 'tier': entry['tier'] = 'PATHOLOGY_LINKED_LESION'
            elif mode == 'type_status': entry['type_status'] = 'schwannoma'
            elif mode == 'source': w['source_dataset'] = 'OTHER_DATASET'
            elif mode == 'ReMIND': w['patient_id'] = 'ReMIND-015'
            else: w['target_roi_name'] = 'other_alias'
            with self.subTest(mode=mode), self.assertRaises((ValueError, KeyError)):
                alias.qualify_alias(entry,w,headers,rt,proof,original_registry_snapshot=original)

    def test_vs_and_brats_sealed_aliases_rejected(self):
        for patient, source in (('case_240','vs-seg'),('tcia-vs-seg::VS-SEG-240','vs-seg'),
            ('BraTS-MEN-RT-0299-1','BraTS2024_MEN_RT')):
            w, headers, rt, proof, entry, original = fixture();w.update(patient_id=patient,source_dataset=source)
            with self.subTest(patient=patient),self.assertRaisesRegex(alias.AliasRejected,'sealed_or_quarantined'):
                alias.qualify_alias(entry,w,headers,rt,proof,original_registry_snapshot=original)

    def test_missing_original_context_and_changed_archive_member_split_refused(self):
        w,headers,rt,proof,entry,original=fixture('015')
        self.assertEqual(w['split'],'validation')
        with self.assertRaisesRegex(alias.AliasRejected,'trusted_original_registry_required'):
            alias.qualify_alias(entry,w,headers,rt,proof)
        for key,value in [('split','train'),('mr_archive_sha256','0'*64),('mr_members_sha256','0'*64),
                          ('rtss_sha256','0'*64),('source_identity_sha256','0'*64)]:
            changed=dict(w,**{key:value});self_consistent=alias.make_entry(changed,proof)
            with self.subTest(field=key),self.assertRaisesRegex(alias.AliasRejected,'trusted_original_witness_changed'):
                alias.qualify_alias(self_consistent,changed,headers,rt,proof,original_registry_snapshot=original)

    def test_pinned_snapshot_replacement_and_wrong_external_sha(self):
        body = package(); raw = json.dumps(body).encode(); pin = alias.target.sha(raw)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'author.json'; path.write_bytes(raw); actual = alias.target.snapshot
            def swap(*args):
                captured=actual(*args);path.write_bytes(b'changed after capture');return captured
            with patch.object(alias.target,'snapshot',side_effect=swap):
                proof=alias.load_package(path,pin,protocol_simulation=True)
                self.assertTrue(proof['protocol_simulation'])
            with self.assertRaises(alias.target.TargetRejected):alias.load_package(path,pin,protocol_simulation=True)

    def test_public_cli_and_wrong_original_registry_stop_before_headers(self):
        with patch.object(sys,'argv',['alias','--propose-registry-only']), \
             patch('sys.stderr',new_callable=io.StringIO), self.assertRaises(SystemExit):alias.main()
        with tempfile.TemporaryDirectory() as tmp,patch.object(alias.target,'header_witness') as source:
            with self.assertRaisesRegex(alias.AliasRejected,'original_external_pins'):
                alias.build_proposal(Path('unused'),alias.target.INPUT_SHA,Path('unused'),'0'*64,
                    Path('unused'),'1'*64,Path(tmp)/'proposal'/'registry.json')
            source.assert_not_called()


if __name__=='__main__':unittest.main()
