"""Small protocol NIfTI snapshots only; never original MR or model execution."""
import copy
import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import nibabel as nib
import numpy as np

from experiments import p5_preop_men_input_contract as contract


def fixture(*, mask=None, mask_affine=None, units='mm', qcode=1, qshift=0, slope=None,
            image_nonfinite=False):
    shape = (6, 7, 8); affine = np.diag([-1., -2., 3., 1.]); affine[:3, 3] = [20., -10., 4.]
    image = np.arange(np.prod(shape), dtype=np.float32).reshape(shape)
    if image_nonfinite: image[0, 0, 0] = np.nan
    if mask is None:
        mask = np.zeros(shape, np.uint8); mask[1, 1, 1] = 1; mask[4, 5, 6] = 3; mask[2, 2, 2] = 2
    data = {}
    for role, values, a in [('image', image, affine),
                          ('reference', mask, affine if mask_affine is None else mask_affine)]:
        obj = nib.Nifti1Image(values, a); obj.header.set_xyzt_units(units)
        q = a.copy(); q[0, 3] += qshift
        obj.set_qform(q, qcode); obj.set_sform(a, 1)
        obj.header.extensions.append(nib.nifti1.Nifti1Extension(6, b'PROTOCOL_FIXTURE'))
        if role == 'reference' and slope is not None: obj.header.set_slope_inter(slope, 0)
        data[role] = gzip.compress(obj.to_bytes(), mtime=0)
    link = {'case_id': 'PROTOCOL-CASE-A', 'exam_id': 'PROTOCOL-EXAM-A',
            'patient_group_id': 'PROTOCOL-PATIENT-A', 't1c_member': 'PROTOCOL-CASE-A/t1c.nii.gz',
            'seg_member': 'PROTOCOL-CASE-A/seg.nii.gz'}
    proof = {'origin': 'PROTOCOL_FIXTURE', 'source': copy.deepcopy(contract.source.TARGET), 'links': [link]}
    record = {'schema': contract.SCHEMA, 'origin': 'PROTOCOL_FIXTURE', 'source': copy.deepcopy(contract.source.TARGET),
        'source_index_sha256': contract.source.SOURCE_INDEX,
        'coordinate_frame': contract.FRAME,
        'case_id': link['case_id'], 'exam_id': link['exam_id'], 'patient_group_id': link['patient_group_id'],
        'grouping_evidence_sha256': contract.json_sha(proof)}
    for role, name in [('image', 't1c'), ('reference', 'seg')]:
        record[role] = {'role': name, 'member': link[name+'_member'],
                        'sha256': contract.sha(data[role]), 'bytes': len(data[role])}
    return record, proof, data


def validate(record, proof, data):
    return contract.validate_snapshots(record, expected_record_sha256=contract.json_sha(record),
        group_proof=proof, expected_group_sha256=contract.json_sha(proof),
        image_bytes=data['image'], reference_bytes=data['reference'])


class PreopMenContractTests(unittest.TestCase):
    def test_multilabel_core_preserves_every_component_axes_and_atlas_binding(self):
        record, proof, data = fixture(); core, result = validate(record, proof, data)
        self.assertEqual(core.shape, (8, 7, 6)); self.assertEqual(int(core.sum()), 2)
        self.assertEqual(core[1, 1, 1], 1); self.assertEqual(core[6, 5, 4], 1)
        self.assertEqual(core[2, 2, 2], 0)
        self.assertEqual(result['components_26'], 2); self.assertEqual(result['label_counts']['2'], 1)
        self.assertEqual(result['image']['extensions_count'], 1)
        self.assertEqual(result['coordinate_frame'], 'SRI24_ATLAS_LPS_MM')
        self.assertEqual(result['image_label_corner_error_mm'], 0)
        self.assertIsNone(result['original_DICOM_identity'])
        for key in ('actual_source_attested', 'usable_for_training', 'real_fit_allowed',
                    'product_admitted', 'can_overlay_original_DICOM', 'largest_component_selected'):
            self.assertIs(result[key], False)
        self.assertEqual(result['origin'], 'PROTOCOL_FIXTURE'); self.assertEqual(result['lesion_type_status'], 'unknown')
        original_target = copy.deepcopy(contract.source.TARGET)
        result['source']['entity'] = 'CHANGED_BY_CALLER'
        self.assertEqual(contract.source.TARGET, original_target)
        contract.validate_binding(record, expected_record_sha256=contract.json_sha(record), group_proof=proof,
                                  expected_group_sha256=contract.json_sha(proof))
        changed_record, changed_proof = copy.deepcopy(record), copy.deepcopy(proof)
        changed_record['source']['entity'] = changed_proof['source']['entity'] = 'CHANGED_BY_CALLER'
        changed_record['grouping_evidence_sha256'] = contract.json_sha(changed_proof)
        with self.assertRaisesRegex(contract.PreopMenRejected, 'wrong_preoperative_source'):
            contract.validate_binding(changed_record, expected_record_sha256=contract.json_sha(changed_record),
                group_proof=changed_proof, expected_group_sha256=contract.json_sha(changed_proof))

    def test_source_roles_grouping_and_fictional_dicom_reject_before_decode(self):
        for mode in ('source', 'version', 'role', 'case', 'exam', 'patient', 'group_proof', 'member', 'path', 'DICOM'):
            record, proof, data = fixture()
            if mode == 'source': record['source']['entity'] = 'syn51718026'
            elif mode == 'version': record['source']['version'] = 1
            elif mode == 'role': record['image']['role'] = 'seg'
            elif mode == 'case': record['case_id'] = 'OTHER-CASE'
            elif mode == 'exam': record['exam_id'] = 'OTHER-EXAM'
            elif mode == 'patient': record['patient_group_id'] = None
            elif mode == 'group_proof': proof['links'][0]['patient_group_id'] = 'OTHER-PATIENT'
            elif mode == 'member': record['image']['member'] = 'OTHER/t1c.nii.gz'
            elif mode == 'path': record['image']['member'] = '../t1c.nii.gz'
            else: record['DICOM_StudyInstanceUID'] = '1.2.3.4'
            with self.subTest(mode=mode), patch.object(contract.native, 'read_native') as reader, \
                 self.assertRaises(contract.PreopMenRejected): validate(record, proof, data)
            reader.assert_not_called()

    def test_wrong_external_pins_and_damaged_snapshots_reject_before_decode(self):
        record, proof, data = fixture()
        with patch.object(contract.native, 'read_native') as reader:
            with self.assertRaisesRegex(contract.PreopMenRejected, 'case_evidence_sha'):
                contract.validate_snapshots(record, expected_record_sha256='f'*64, group_proof=proof,
                    expected_group_sha256=contract.json_sha(proof), image_bytes=data['image'], reference_bytes=data['reference'])
            reader.assert_not_called()
        for mode in ('sha', 'bytes', 'truncated'):
            record, proof, data = fixture()
            if mode == 'sha': record['image']['sha256'] = 'f'*64
            elif mode == 'bytes': record['reference']['bytes'] += 1
            else: data['image'] = data['image'][:-1]
            with self.subTest(mode=mode), patch.object(contract.native, 'read_native') as reader, \
                 self.assertRaises(contract.PreopMenRejected): validate(record, proof, data)
            reader.assert_not_called()
        record, proof, data = fixture(); data['image'] = b'broken gzip'
        record['image'].update(bytes=len(data['image']), sha256=contract.sha(data['image']))
        with self.assertRaisesRegex(contract.PreopMenRejected, 'gzip_snapshot_invalid'): validate(record, proof, data)
        record, proof, data = fixture()
        data['image'] = gzip.compress(gzip.decompress(data['image'])[:348], mtime=0)
        record['image'].update(bytes=len(data['image']), sha256=contract.sha(data['image']))
        with self.assertRaises(contract.PreopMenRejected): validate(record, proof, data)

    def test_caller_mutation_after_binding_cannot_change_published_case_identity(self):
        record, proof, data = fixture(); original = contract._plain
        def mutate_after_capture(raw, ref):
            record['case_id'] = 'LATE-OTHER-CASE'
            proof['links'][0]['patient_group_id'] = 'LATE-OTHER-PATIENT'
            return original(raw, ref)
        with patch.object(contract, '_plain', side_effect=mutate_after_capture):
            _, result = validate(record, proof, data)
        self.assertEqual(result['case_id'], 'PROTOCOL-CASE-A')
        self.assertEqual(result['patient_group_id'], 'PROTOCOL-PATIENT-A')

    def test_independent_reader_rejects_axis_flip_even_with_unchanged_shape_and_affine(self):
        record, proof, data = fixture(); original = contract.native.read_native
        def wrong_axis(snapshot, role):
            values, affine, info = original(snapshot, role)
            return np.flip(values, axis=0).copy(), affine, info
        with patch.object(contract.native, 'read_native', side_effect=wrong_axis), \
             self.assertRaisesRegex(contract.PreopMenRejected, 'independent_axis_or_values_changed'):
            validate(record, proof, data)

    def test_units_forms_same_shape_world_drift_and_nonfinite(self):
        for mode in ('meter', 'qmissing', 'qconflict', 'grid', 'nan', 'shape'):
            kwargs = {}
            if mode == 'meter': kwargs['units'] = 'meter'
            elif mode == 'qmissing': kwargs['qcode'] = 0
            elif mode == 'qconflict': kwargs['qshift'] = .002
            elif mode == 'grid':
                a = np.diag([-1., -2., 3., 1.]); a[:3, 3] = [20.002, -10., 4.]
                kwargs['mask_affine'] = a
            elif mode == 'nan': kwargs['image_nonfinite'] = True
            else:
                m = np.zeros((6, 8, 7), np.uint8); m[1, 1, 1] = 1; kwargs['mask'] = m
            with self.subTest(mode=mode), self.assertRaises(contract.PreopMenRejected): validate(*fixture(**kwargs))

    def test_label_four_fractional_edema_only_empty_and_scaling_reject(self):
        for mode in ('four', 'fractional', 'edema_only', 'empty', 'scaled'):
            m = np.zeros((6, 7, 8), np.float32)
            m[1, 1, 1] = {'four': 4, 'fractional': 1.5, 'edema_only': 2, 'empty': 0, 'scaled': 1}[mode]
            kwargs = {'mask': m}
            if mode == 'scaled': kwargs['slope'] = 2
            with self.subTest(mode=mode), self.assertRaises(contract.PreopMenRejected): validate(*fixture(**kwargs))

    def test_save_reload_binding_partial_file_and_qualification_forgery(self):
        record, proof, data = fixture(); _, result = validate(record, proof, data)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'report.json'; pin = contract.save_report(path, result)
            self.assertEqual(contract.load_report(path, expected_sha256=pin, expected_binding=result), result)
            with self.assertRaises(contract.PreopMenRejected): contract.save_report(path, result)
            changed = copy.deepcopy(result); changed['core_sha256'] = 'f'*64
            with self.assertRaises(contract.PreopMenRejected): contract.load_report(path, expected_sha256=pin, expected_binding=changed)
            path.write_bytes(b'{')
            with self.assertRaises(contract.PreopMenRejected): contract.load_report(path, expected_sha256=contract.sha(b'{'), expected_binding=result)
            for mode in ('training', 'largest', 'all_nonzero', 'core_count', 'clinical_claim', 'DICOM'):
                bad = copy.deepcopy(result)
                if mode == 'training': bad['usable_for_training'] = True
                elif mode == 'largest': bad['largest_component_selected'] = True
                elif mode == 'all_nonzero': bad['core_labels'] = [1, 2, 3]
                elif mode == 'core_count': bad['core_voxels'] += 1
                elif mode == 'clinical_claim': bad['status'] = 'CLINICALLY_VALIDATED'
                else: bad['original_DICOM_identity'] = {'StudyInstanceUID': '1.2.3'}
                raw = json.dumps(bad).encode(); path.write_bytes(raw)
                with self.subTest(mode=mode), self.assertRaises(contract.PreopMenRejected):
                    contract.load_report(path, expected_sha256=contract.sha(raw), expected_binding=bad)

    def test_corrupt_staging_is_not_published(self):
        _, result = validate(*fixture())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'report.json'; original = contract.load_report
            def corrupt(p, **kwargs):
                with Path(p).open('ab') as stream: stream.write(b'broken')
                return original(p, **kwargs)
            with patch.object(contract, 'load_report', side_effect=corrupt), self.assertRaises(contract.PreopMenRejected):
                contract.save_report(path, result)
            self.assertFalse(path.exists()); self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_default_cli_only_prepares_missing_evidence_without_network_or_MR(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(contract.source, 'source_contract', return_value={
                'index_sha256': contract.source.SOURCE_INDEX, 'request_sha256': contract.source.SOURCE_REQUEST}), \
             patch.object(contract.source, 'read_token') as token, patch.object(contract.source, 'NativeTransport') as transport, \
             patch.object(contract.native, 'read_native') as reader:
            path = Path(tmp)/'plan.json'
            with patch.object(sys, 'argv', ['contract', '--output', str(path)]): self.assertEqual(contract.main(), 0)
            value = json.loads(path.read_text()); self.assertEqual(value['status'], 'NOT_READY')
            self.assertIsNone(value['actual_cases']); self.assertIsNone(value['member_sha256'])
            self.assertIsNone(value['actual_transfer_bytes']); self.assertIsNone(value['execution_argv'])
            self.assertEqual(value['unknown_label_4'], 'REJECT_NOT_TUMOR_OR_SILENT_BACKGROUND')
            plan = contract.prepare_plan(); plan['source']['entity'] = 'CHANGED_BY_CALLER'
            self.assertEqual(contract.source.TARGET['entity'], 'syn51514055')
            token.assert_not_called(); transport.assert_not_called(); reader.assert_not_called()


if __name__ == '__main__': unittest.main()
