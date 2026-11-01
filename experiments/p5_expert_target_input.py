"""Source-linked expert clinical targets and one fixed VS004 reference preflight.

No pathological label is invented; no classification or product admission is made.
Rasterization supports only disjoint simple CLOSED_PLANAR polygons on explicit SOP
planes, including pixel centres exactly on an edge. XOR/keyhole/nesting stops.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CASE = 'VS-SEG-004'
INPUT_SHA = '142a661f54b66d78de476b6be71828e440100a7f9b664dfa8e7f3a2555227d79'
INDEX_SHA = '65802f16f2326c8ec6108292e8b1d23dab9d0a04e764f64999dace6eb06e71c8'
SOURCE_NOTE_SHA = '6b7ffab3649f63cca1354b9351db08dcc39ef62ecc21f7d2ed451a508db6b48a'
PAPER = 'https://pmc.ncbi.nlm.nih.gov/articles/PMC8553833/'
TIER = 'EXPERT_CLINICAL_LINKED_TARGET'
LABEL_SCHEMA = 'MUI_GRADED_TARGET_LABEL_V1'
RASTER = 'SIMPLE_SOP_PLANE_PIXEL_CENTRE_BOUNDARY_INCLUDED_V1'
EPS_INDEX = 1e-9
PLANE_MM = .001


class TargetRejected(ValueError):
    pass


def require(ok, code):
    if not ok: raise TargetRejected(code)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def jd(data):
    return sha(json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False).encode())


def snapshot(path, expected_sha, limit):
    with Path(path).open('rb') as f: data = f.read(limit+1)
    require(len(data) <= limit and sha(data) == expected_sha, 'external_file_sha_or_limit')
    return data


def json_pin(path, pin):
    return json.loads(snapshot(path, pin, 16*1024**2))


def source_inputs(path, pin):
    require(pin == INPUT_SHA, 'inputs_pin_not_approved')
    inputs = json_pin(path, pin)
    index = json_pin(Path(path).parent/'evidence-index.json', INDEX_SHA)
    json_pin(Path(path).parent/'official-source-notes.json', SOURCE_NOTE_SHA)
    return inputs, {v['path']: v for v in index['archives']}


def captured_members(item, index):
    """One bounded archive snapshot, then independently pinned exact members."""
    source = index[item['archive']]
    raw = snapshot(ROOT/source['path'], source['sha256'], 512*1024**2)
    require(len(raw) == source['bytes'], 'archive_byte_count')
    expected = {r['member']: r for r in item['members']}
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        infos = [v for v in z.infolist() if not v.is_dir()]
        require(len(infos) == len(expected) and {v.filename for v in infos} == set(expected), 'archive_members')
        result = {}
        for v in infos:
            e = expected[v.filename]
            require(not v.flag_bits & 1 and 0 < v.file_size <= 16*1024**2 and v.file_size == e['bytes'], 'member_size')
            with z.open(v) as f: value = f.read(16*1024**2+1)
            require(sha(value) == e['sha256'] and len(value) == v.file_size, 'member_digest')
            if v.filename.lower().endswith('.dcm'): result[v.filename] = value
    return result


def header_witness(record, index):
    import pydicom
    patient = record['patient_id']
    images = [v for v in record['raw_inputs'] if v['role'] == 'MR']
    targets = [v for v in record['raw_inputs'] if v.get('selected_for_native_reference')]
    require(len(images) == len(targets) == 1, 'selected_source_or_target')
    mr_bytes = captured_members(images[0], index)
    rt_bytes = captured_members(targets[0], index)
    selected = targets[0]['selected_original_member']
    require(selected['member'] in rt_bytes and sha(rt_bytes[selected['member']]) == selected['sha256'], 'selected_rtss_digest')
    headers = [pydicom.dcmread(io.BytesIO(v), stop_before_pixels=True) for v in mr_bytes.values()]
    rt = pydicom.dcmread(io.BytesIO(rt_bytes[selected['member']]), stop_before_pixels=True)
    witness = bind_headers(headers, rt, patient, record['annotation_semantic']['roi_name'])
    witness.update(patient_id=patient, split=record['split'], source_dataset=record['source_dataset'],
        mr_archive_sha256=index[images[0]['archive']]['sha256'], rtss_sha256=selected['sha256'],
        mr_members_sha256=jd(images[0]['members']), reference_spec_version=RASTER)
    return witness, headers, rt, mr_bytes


def bind_headers(headers, rt, patient, roi_name):
    from p5_download_and_prep_vs15 import _target_rt_reference
    require(bool(headers), 'empty_mr_headers')
    identities = {}
    for tag in ('PatientID', 'StudyInstanceUID', 'SeriesInstanceUID', 'FrameOfReferenceUID'):
        values = {str(getattr(h, tag, '')) for h in headers}
        require(len(values) == 1 and '' not in values, 'mixed_or_missing_' + tag)
        identities[tag] = next(iter(values))
    require(identities['PatientID'] == patient and str(rt.PatientID) == patient
            and str(rt.StudyInstanceUID) == identities['StudyInstanceUID'], 'target_patient_or_study')
    sops = [str(getattr(h, 'SOPInstanceUID', '')) for h in headers]
    require(all(sops) and len(set(sops)) == len(sops), 'duplicate_or_missing_sop')
    rois = [r for r in rt.StructureSetROISequence if str(r.ROIName) == roi_name]
    require(len(rois) == 1, 'target_roi_identity')
    roi = rois[0]
    frames = {str(f.FrameOfReferenceUID) for f in rt.ReferencedFrameOfReferenceSequence}
    require(frames == {identities['FrameOfReferenceUID']} and str(roi.ReferencedFrameOfReferenceUID) in frames,
            'target_frame_of_reference')
    require(_target_rt_reference(rt, roi_name, identities['SeriesInstanceUID'], set(sops)), 'target_mr_references')
    contours = [c for c in rt.ROIContourSequence if int(c.ReferencedROINumber) == int(roi.ROINumber)]
    require(len(contours) == 1 and len(contours[0].ContourSequence) > 0, 'target_contours_missing')
    grid = []
    for h in sorted(headers, key=lambda h: str(h.SOPInstanceUID)):
        grid.append({'sop': str(h.SOPInstanceUID), 'iop': list(map(float, h.ImageOrientationPatient)),
            'ipp': list(map(float, h.ImagePositionPatient)), 'spacing': list(map(float, h.PixelSpacing)),
            'shape': [int(h.Rows), int(h.Columns)]})
    return {'source_identity_sha256': jd(identities), 'source_header_geometry_sha256': jd(grid),
        'ordered_sop_set_sha256': jd(sorted(sops)), 'mr_frames': len(headers),
        'target_roi_number': int(roi.ROINumber), 'target_roi_name': roi_name,
        'contour_count': len(contours[0].ContourSequence),
        'point_count': sum(int(c.NumberOfContourPoints) for c in contours[0].ContourSequence)}


def build_registry(inputs_path, pin):
    """Proposal from independently pinned source evidence; must be reviewed/pinned before execution."""
    inputs, index = source_inputs(inputs_path, pin)
    entries = {}
    for record in inputs['records']:
        patient = record['patient_id']
        if record['target_label'] != 0:
            entries[patient] = {'tier': 'CASE_LEVEL_CLASS_ONLY', 'reason': 'REGION_SOURCE_OR_TARGET_SEMANTICS_UNRESOLVED',
                'pathology_confirmed_for_region': False, 'development_label_admitted': False}
            continue
        witness, _, _, _ = header_witness(record, index)
        if witness['target_roi_name'].casefold() != 'tv':
            entries[patient] = {'tier': 'CASE_LEVEL_CLASS_ONLY', 'bindings': witness,
                'reason': 'TARGET_ALIAS_SEMANTIC_MAPPING_NOT_IN_PUBLISHED_TV_PROFILE',
                'pathology_confirmed_for_region': False, 'development_label_admitted': False}
            continue
        entries[patient] = {'tier': TIER, 'bindings': witness,
            'evidence': {'paper': PAPER, 'source_note_sha256': SOURCE_NOTE_SHA, 'inputs_sha256': INPUT_SHA,
                         'basis': 'PUBLISHED_SINGLE_UNILATERAL_VS_COHORT_AND_CONSENSUS_TV_WITH_EXPLICIT_MR_OBJECT_LINKS'},
            'postoperative_status': 'CASE_LEVEL_UNKNOWN', 'pathology_confirmed_for_region': False,
            'usable_for_training': False, 'real_fit_allowed': False, 'lesion_type_admission': False}
    return {'schema': LABEL_SCHEMA, 'scope': 'DEVELOPER_LABEL_COMPONENT_NOT_TRAINING_OR_PRODUCT_APPROVAL', 'entries': entries}


def qualify_label(entry, expected, *, pathology_proof=None):
    from p5_classification_dataset import (
        NONTRAIN_VS_CASES,
        QUARANTINED_BRATS_EVAL_CASES,
        _patient_key,
    )
    tier = entry.get('tier')
    if tier in ('CASE_LEVEL_CLASS_ONLY', 'UNVERIFIED'):
        return {'status': 'NOT_ADMITTED_REGION_LABEL', 'tier': tier, 'pathology_confirmed_for_region': False}
    require(entry.get('bindings') == expected, 'label_source_or_reference_binding')
    key = _patient_key(expected['patient_id'], expected['source_dataset'])
    require(key not in NONTRAIN_VS_CASES | QUARANTINED_BRATS_EVAL_CASES, 'sealed_or_development_patient')
    if tier == 'PATHOLOGY_LINKED_LESION':
        require(entry.get('pathology_confirmed_for_region') is True, 'pathology_flag_missing')
        require(isinstance(pathology_proof, dict) and pathology_proof.get('bindings') == expected
                and pathology_proof.get('original_document_sha256') == entry.get('pathology_document_sha256')
                and isinstance(entry.get('pathology_document_sha256'), str)
                and len(entry['pathology_document_sha256']) == 64
                and all(c in '0123456789abcdef' for c in entry['pathology_document_sha256'])
                and pathology_proof.get('scope') == 'PATHOLOGY_LINKED_LESION'
                and pathology_proof.get('evidence_origin') == 'EXTERNALLY_REVIEWED_PATHOLOGY_DOCUMENT',
                'independent_pathology_link_missing')
        pathology = True
    else:
        require(tier == TIER and expected['source_dataset'] == 'TCIA_Vestibular_Schwannoma_SEG'
                and expected['target_roi_name'].casefold() == 'tv', 'unsupported_clinical_tier_or_source')
        evidence = entry.get('evidence', {})
        require(evidence == {'paper': PAPER, 'source_note_sha256': SOURCE_NOTE_SHA, 'inputs_sha256': INPUT_SHA,
            'basis': 'PUBLISHED_SINGLE_UNILATERAL_VS_COHORT_AND_CONSENSUS_TV_WITH_EXPLICIT_MR_OBJECT_LINKS'}, 'clinical_original_evidence_missing')
        require(entry.get('pathology_confirmed_for_region') is False, 'clinical_label_falsely_pathological')
        pathology = False
    require(entry.get('usable_for_training') is False and entry.get('real_fit_allowed') is False
            and entry.get('lesion_type_admission') is False, 'unapproved_training_or_product_claim')
    return {'status': 'DEVELOPMENT_LABEL_COMPONENT_QUALIFIED', 'tier': tier,
        'pathology_confirmed_for_region': pathology, 'type_status': 'unknown',
        'usable_for_training': False, 'real_fit_allowed': False, 'lesion_type_admission': False}


def cross(a, b):
    return float(a[0]*b[1]-a[1]*b[0])


def on_edge(point, a, b):
    import numpy as np
    return abs(cross(b-a, point-a)) <= EPS_INDEX and bool(np.all(point >= np.minimum(a, b)-EPS_INDEX)
        and np.all(point <= np.maximum(a, b)+EPS_INDEX))


def edges_meet(a, b, c, d):
    x, y, z, w = cross(b-a, c-a), cross(b-a, d-a), cross(d-c, a-c), cross(d-c, b-c)
    if ((x > EPS_INDEX and y < -EPS_INDEX) or (x < -EPS_INDEX and y > EPS_INDEX)) and (
            (z > EPS_INDEX and w < -EPS_INDEX) or (z < -EPS_INDEX and w > EPS_INDEX)):
        return True
    return on_edge(c, a, b) or on_edge(d, a, b) or on_edge(a, c, d) or on_edge(b, c, d)


def inside(point, polygon):
    included = False
    for i, a in enumerate(polygon):
        b = polygon[(i+1) % len(polygon)]
        if on_edge(point, a, b): return True
        if (a[1] > point[1]) != (b[1] > point[1]):
            intersection = a[0]+(point[1]-a[1])*(b[0]-a[0])/(b[1]-a[1])
            if point[0] < intersection: included = not included
    return included


def simple_polygon(polygon):
    import numpy as np
    require(len(polygon) >= 3 and np.isfinite(polygon).all(), 'polygon_points')
    n = len(polygon)
    require(all(np.linalg.norm(polygon[i]-polygon[j]) > EPS_INDEX for i in range(n) for j in range(i)), 'duplicate_vertex_keyhole_unsupported')
    require(abs(sum(cross(polygon[i], polygon[(i+1) % n]) for i in range(n))) > EPS_INDEX, 'zero_polygon_area')
    for i in range(n):
        for j in range(i):
            if i == j+1 or (i == n-1 and j == 0): continue
            require(not edges_meet(polygon[i], polygon[(i+1) % n], polygon[j], polygon[(j+1) % n]), 'self_intersection_or_keyhole')


def rasterize(series, rt, witness, *, progress=None):
    import numpy as np
    headers = series.datasets
    source = bind_headers(headers, rt, witness['patient_id'], witness['target_roi_name'])
    require(all(source[k] == witness[k] for k in source), 'source_witness_changed')
    require(series.affine is not None and series.source_binding is not None and series.geometry_binding is not None, 'full_source_grid_required')
    mask = np.zeros(series.volume.shape, np.uint8)
    by_sop = {str(h.SOPInstanceUID): (i, h) for i, h in enumerate(headers)}
    target = next(c for c in rt.ROIContourSequence if int(c.ReferencedROINumber) == witness['target_roi_number'])
    polygons = {}; maximum_plane = 0.; point_count = 0
    stats = {} if progress is None else progress
    stats.update(planned_contours=witness['contour_count'], planned_points=witness['point_count'],
                 contours_attempted=0, contours_validated=0, points_validated=0)
    for contour in target.ContourSequence:
        stats['contours_attempted'] += 1
        require(str(contour.ContourGeometricType) == 'CLOSED_PLANAR', 'unsupported_xor_or_contour_type')
        points = np.asarray(contour.ContourData, dtype=float)
        require(points.size == 3*int(contour.NumberOfContourPoints), 'contour_point_count')
        points = points.reshape(-1, 3); require(np.isfinite(points).all(), 'nonfinite_contour')
        refs = [str(r.ReferencedSOPInstanceUID) for r in contour.ContourImageSequence]
        require(len(refs) == 1 and refs[0] in by_sop, 'one_explicit_contour_sop_required')
        layer, frame = by_sop[refs[0]]
        origin = np.asarray(frame.ImagePositionPatient, float); iop = np.asarray(frame.ImageOrientationPatient, float)
        row, col = iop[:3], iop[3:]; normal = np.cross(row, col); normal /= np.linalg.norm(normal)
        delta = points-origin; plane = np.abs(delta@normal)
        require(np.isfinite(plane).all() and float(plane.max()) <= PLANE_MM, 'contour_wrong_sop_plane')
        maximum_plane = max(maximum_plane, float(plane.max())); spacing = np.asarray(frame.PixelSpacing, float)
        poly = np.c_[delta@row/spacing[1], delta@col/spacing[0]]
        require(bool((poly >= -.5).all() and (poly[:, 0] < int(frame.Columns)-.5).all()
                     and (poly[:, 1] < int(frame.Rows)-.5).all()), 'contour_outside_native_domain')
        indices = np.c_[points, np.ones(len(points))] @ np.linalg.inv(series.affine).T
        require(np.isfinite(indices).all() and bool((np.abs(indices[:, 2]-layer)*np.linalg.norm(series.affine[:3, 2]) <= PLANE_MM).all())
                and np.allclose(indices[:, :2], poly, rtol=0, atol=PLANE_MM/max(spacing)), 'contour_full_grid_mismatch')
        simple_polygon(poly)
        for old in polygons.get(layer, []):
            require(not any(edges_meet(a, poly[(i+1) % len(poly)], c, old[(j+1) % len(old)])
                            for i, a in enumerate(poly) for j, c in enumerate(old))
                    and not inside(poly[0], old) and not inside(old[0], poly), 'intersecting_or_nested_contours_unsupported')
        polygons.setdefault(layer, []).append(poly); point_count += len(points)
        stats['contours_validated'] += 1; stats['points_validated'] = point_count
    require(len(target.ContourSequence) == witness['contour_count'] and point_count == witness['point_count'], 'missing_target_contours')
    for layer, polys in polygons.items():
        for poly in polys:
            lo = np.maximum(np.ceil(poly.min(0)-EPS_INDEX).astype(int), 0)
            hi = np.minimum(np.floor(poly.max(0)+EPS_INDEX).astype(int), np.asarray(mask.shape[:0:-1])-1)
            for y in range(int(lo[1]), int(hi[1])+1):
                for x in range(int(lo[0]), int(hi[0])+1):
                    if inside(np.array([x, y], dtype=float), poly): mask[layer, y, x] = 1
    require(bool(mask.any()), 'empty_rasterized_reference')
    return mask, {'algorithm': RASTER, 'pixel_rule': 'INTEGER_PIXEL_CENTRES_BOUNDARY_INCLUDED_NO_POLYGON_CLIP',
        'supported_topology': 'DISJOINT_SIMPLE_CLOSED_PLANAR_ONLY', 'contours': witness['contour_count'],
        'points': point_count, 'slices': len(polygons), 'max_referenced_plane_error_mm': maximum_plane,
        'reference_voxels': int(np.count_nonzero(mask)), 'source_resampled': False,
        'cross_product_epsilon_index_squared': EPS_INDEX, 'coordinate_epsilon_index': EPS_INDEX}


def save_reference(path, mask, bindings):
    import numpy as np
    from neurovfm_lesion_feature_probe import array_digest
    metadata = {'schema': 'MUI_SOURCE_GRID_EXPERT_REFERENCE_V1', 'bindings': bindings,
        'mask_sha256': array_digest(mask), 'algorithm': RASTER, 'tier': TIER,
        'reference_origin': 'RTSTRUCT_INTERPOLATED_CONTOURS_NEW_RASTERIZATION',
        'pathology_confirmed_for_region': False, 'usable_for_training': False,
        'real_fit_allowed': False, 'lesion_type_admission': False, 'type_status': 'unknown'}
    with Path(path).open('xb') as f:
        np.savez_compressed(f, mask=mask, metadata_json=np.frombuffer(json.dumps(metadata, sort_keys=True).encode(), np.uint8))
    pin = sha(Path(path).read_bytes()); loaded, meta = load_reference(path, pin, bindings)
    require(loaded.dtype == mask.dtype and loaded.shape == mask.shape and loaded.tobytes() == mask.tobytes() and meta == metadata,
            'reference_roundtrip_changed')
    return {'file_sha256': pin, 'mask_sha256': metadata['mask_sha256'], 'bindings': bindings, 'safe_roundtrip': True}


def load_reference(path, expected_sha, expected_bindings):
    import numpy as np
    from neurovfm_lesion_feature_probe import array_digest
    raw = snapshot(path, expected_sha, 256*1024**2)
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        info = z.infolist()
        require(len(info) == 2 and {v.filename for v in info} == {'mask.npy', 'metadata_json.npy'}
            and all(0 < v.file_size <= 256*1024**2 and not v.flag_bits & 1 for v in info), 'reference_archive_members')
        for name in ('mask.npy', 'metadata_json.npy'):
            with z.open(name) as stream:
                version = np.lib.format.read_magic(stream)
                require(version in ((1, 0), (2, 0)), 'reference_npy_version')
                reader = np.lib.format.read_array_header_1_0 if version == (1, 0) else np.lib.format.read_array_header_2_0
                shape, fortran, dtype = reader(stream, max_header_size=8192)
                require(not fortran and dtype == np.uint8, 'reference_npy_dtype')
                require((shape == tuple(expected_bindings['shape_zyx']) if name == 'mask.npy'
                         else len(shape) == 1 and 0 < shape[0] < 65536), 'reference_npy_shape')
                require(stream.tell()+int(np.prod(shape)) == z.getinfo(name).file_size, 'reference_npy_payload_size')
    with np.load(io.BytesIO(raw), allow_pickle=False) as z:
        encoded = z['metadata_json']; require(encoded.dtype == np.uint8 and encoded.ndim == 1 and len(encoded) < 65536, 'reference_metadata')
        meta = json.loads(encoded.tobytes()); mask = z['mask'].copy()
    require(meta.get('schema') == 'MUI_SOURCE_GRID_EXPERT_REFERENCE_V1' and meta.get('bindings') == expected_bindings
            and meta.get('algorithm') == RASTER and meta.get('tier') == TIER
            and meta.get('reference_origin') == 'RTSTRUCT_INTERPOLATED_CONTOURS_NEW_RASTERIZATION', 'reference_identity')
    require(meta.get('pathology_confirmed_for_region') is False and meta.get('usable_for_training') is False
            and meta.get('real_fit_allowed') is False and meta.get('lesion_type_admission') is False
            and meta.get('type_status') == 'unknown', 'reference_unapproved_qualification')
    require(mask.dtype == np.uint8 and mask.ndim == 3 and list(mask.shape) == expected_bindings['shape_zyx']
            and bool(mask.any()) and np.all((mask == 0) | (mask == 1))
            and array_digest(mask) == meta['mask_sha256'], 'reference_mask_shape_or_digest')
    return mask, meta


def prepare_tokens(series, mask, mr_dir):
    from unittest.mock import patch

    import numpy as np
    import SimpleITK as sitk
    from neurovfm_lesion_feature_probe import (
        PATCH,
        SOURCE,
        array_digest,
        nearest_neighbor_footprints,
        physical_affine,
        recover_token_selection,
        validate_groups,
        validate_support_sets,
        verify_loaded_lattice,
        voxel_support_coverage,
    )
    from neurovfm_real_input_technical_probe import _load_official_preprocessor
    from neurovfm_static_audit import _verify_source_manifest
    source = _verify_source_manifest(SOURCE)
    cls, _ = _load_official_preprocessor(SOURCE)
    io_module = sys.modules['neurovfm.data.io']; pp = sys.modules['neurovfm.pipelines.preprocessor']
    raw_load, raw_process, raw_prepare = io_module.load_dicom_file, io_module.preprocess_image, pp.prepare_for_inference
    trace = {}
    def loaded(*args, **kwargs):
        image = raw_load(*args, **kwargs); require(image is not None, 'official_dicom_load_failed')
        trace['loaded'] = image
        trace['loaded_error'] = verify_loaded_lattice(series.affine, physical_affine(image), series.volume.shape)
        require(np.array_equal(sitk.GetArrayFromImage(image).astype(np.float32), series.volume), 'official_source_values_or_order')
        return image
    def processed(*args, **kwargs):
        image = raw_process(*args, **kwargs); trace['processed'] = image
        return image
    def array(*args, **kwargs):
        values = raw_prepare(*args, **kwargs); require(values is not None, 'official_prepare_failed')
        trace.update(values=values[0][0], foreground=values[1], view=values[2]); return values
    with patch.object(io_module, 'load_dicom_file', side_effect=loaded), \
         patch.object(io_module, 'preprocess_image', side_effect=processed), \
         patch.object(pp, 'prepare_for_inference', side_effect=array):
        batch = cls().load_study([mr_dir], modality='mri')
    tokenizer = sys.modules['neurovfm.data.preprocess'].tokenize_volume
    full, coords, _ = tokenizer(trace['values'], trace['foreground'], patch_size=PATCH, remove_background=False)
    full = full.astype(np.float32); processed_affine = physical_affine(trace['processed'])
    nn, nn_info = nearest_neighbor_footprints(mask, series.affine, processed_affine, trace['processed'].GetSize(), trace['view'], allow_empty=True)
    support, coverage = voxel_support_coverage(mask, series.affine, processed_affine, trace['loaded'], trace['processed'], trace['view'], coords, nn)
    defaults = batch['coords'].numpy()
    selected, recovery = recover_token_selection(full, coords, batch['img'].numpy(), defaults, np.array(sorted(support), dtype=int))
    chosen = coords[selected]; validate_support_sets(set(), nn, support, support, {tuple(c) for c in chosen})
    lesion = [i for i, c in enumerate(chosen) if tuple(c) in support]
    default_set = {tuple(c) for c in defaults}
    control = sorted((i for i, c in enumerate(chosen) if tuple(c) not in support and tuple(c) in default_set),
                     key=lambda i: tuple(chosen[i]))[:len(lesion)]
    validate_groups(lesion, control)
    require(np.isfinite(full[selected]).all(), 'nonfinite_prepared_tokens')
    return {'official_source': source, 'source_loaded_corner_error_mm': trace['loaded_error'],
        'support_coverage': coverage, 'nn': nn_info, 'recovery': recovery,
        'reference_token_indices': lesion, 'control_token_indices': control,
        'token_coordinates_sha256': array_digest(chosen), 'selected_patch_values_sha256': array_digest(full[selected])}


def run_fixed_reference(record, index, entry, registry_sha, work, *, prepare=None, progress=None):
    from neurovfm_lesion_feature_probe import read_source_limited

    from vs_seg_t1_adapter import _identity_mr_rescale_digest
    state = {} if progress is None else progress
    state.update(stage='SOURCE_HEADER_BINDING', source_snapshot='RUNNING')
    witness, _, rt, images = header_witness(record, index)
    state['source_snapshot'] = 'PASS'
    state['source_witness'] = witness
    state.update(stage='LABEL_QUALIFICATION', label_qualification='RUNNING')
    label = qualify_label(entry, witness)
    require(label['status'] == 'DEVELOPMENT_LABEL_COMPONENT_QUALIFIED' and label['tier'] == TIER, 'expert_label_not_qualified')
    state['label_qualification'] = label
    mr_dir = work/'mr'; mr_dir.mkdir()
    for i, value in enumerate(images.values()):
        with (mr_dir/f'{i:04}.dcm').open('xb') as f: f.write(value)
    state.update(stage='SOURCE_PIXEL_READER', source_grid='RUNNING')
    counts = []; volumes = read_source_limited(str(mr_dir), counts).series
    require(len(volumes) == 1 and counts and max(counts) <= 4, 'single_source_or_reader_budget')
    series = volumes[0]
    require(series.affine is not None and series.source_binding is not None and series.geometry_binding is not None, 'source_full_grid_not_bound')
    state['stage'] = 'SOURCE_GRID_RESCALE'
    rescale_sha = _identity_mr_rescale_digest(series)
    state.update(source_grid='PASS', reader_worker_limits_requested=counts, rescale_identity_sha256=rescale_sha)
    state.update(stage='REFERENCE_RASTERIZATION', reference_generation='RUNNING')
    state['raster_progress'] = {}
    mask, raster = rasterize(series, rt, witness, progress=state['raster_progress'])
    state['rasterization'] = raster
    bindings = {'patient_id': witness['patient_id'], 'source_binding_sha256': jd(series.source_binding),
        'geometry_binding_sha256': jd(series.geometry_binding), 'source_witness_sha256': jd(witness),
        'reference_version': jd({'witness': witness, 'rasterizer': RASTER}), 'registry_sha256': registry_sha,
        'shape_zyx': list(mask.shape), 'label_tier': TIER}
    state.update(reference_generation='PASS', stage='REFERENCE_SAVE_RELOAD', reference_save='RUNNING')
    artifact = save_reference(work/'source-grid-reference.npz', mask, bindings)
    state['reference_save'] = 'PASS'
    state.update(reference_generation='PASS', source_frames=len(series.datasets), reference_artifact=artifact, preparation='RUNNING', stage='OFFICIAL_INPUT_PREPARATION')
    state['prepared'] = (prepare or prepare_tokens)(series, mask, mr_dir)
    state.update(preparation='PASS', stage='COMPLETE')
    return state


def child(work, inputs, inputs_pin, registry_path, registry_pin):
    result = {'case': CASE, 'status': 'STOPPED_EXPERT_TARGET_INPUT', 'label_qualification': 'NOT_RUN',
        'source_snapshot': 'NOT_RUN', 'source_grid': 'NOT_RUN', 'reference_generation': 'NOT_RUN',
        'reference_save': 'NOT_RUN', 'preparation': 'NOT_RUN', 'stage': 'WAIT_MONITOR',
        'type_status': 'unknown', 'usable_for_training': False, 'real_fit_allowed': False,
        'lesion_type_admission': False, 'pathology_confirmed_for_region': False,
        'encoder_constructed': False, 'head_constructed': False, 'weight_loads': 0, 'forward_intents': 0,
        'encoder_forwards': 0, 'fit_runs': 0, 'registry_sha256': registry_pin}
    try:
        deadline = time.monotonic()+900
        while not (work/'permit').exists():
            require(time.monotonic() < deadline, 'monitor_permit_missing'); time.sleep(.02)
        import torch
        torch.set_num_threads(4); torch.set_num_interop_threads(1)
        manifest, index = source_inputs(inputs, inputs_pin)
        registry = json_pin(registry_path, registry_pin)
        require(registry.get('schema') == LABEL_SCHEMA and registry.get('scope') == 'DEVELOPER_LABEL_COMPONENT_NOT_TRAINING_OR_PRODUCT_APPROVAL', 'registry_schema')
        rows = [r for r in manifest['records'] if r['patient_id'] == CASE]
        require(len(rows) == 1, 'fixed_case_missing')
        result.update(run_fixed_reference(rows[0], index, registry['entries'][CASE], registry_pin, work, progress=result))
        result.update(status='EXPERT_TARGET_REFERENCE_TECHNICAL_PREPARATION_PASSED', reference_generation='PASS', preparation='PASS')
    except Exception as exc:
        result['failure_stage'] = result['stage']
        for name in ('source_snapshot', 'source_grid', 'reference_generation', 'reference_save', 'preparation', 'label_qualification'):
            if result.get(name) == 'RUNNING': result[name] = 'FAILED'
        result['error_type'] = type(exc).__name__
        result['failure_code'] = str(exc) if isinstance(exc, TargetRejected) or type(exc).__name__ == 'ProbeRejected' else 'expert_target_input_exception'
    with (work/'result.json').open('x') as f: json.dump(result, f, indent=2, allow_nan=False)


def parent(output, inputs, inputs_pin, registry_path, registry_pin):
    require(not output.exists(), 'output_exists')
    output.parent.mkdir(exist_ok=True)
    with (output.parent/'attempt-reservation.json').open('x') as f: json.dump({'case': CASE, 'attempt_cap': 1, 'encoder_cap': 0}, f)
    from remind_mr_input_preflight import supervise
    work = Path(tempfile.mkdtemp(prefix='expert-target-', dir=output.parent))
    command = [sys.executable, str(Path(__file__).resolve()), '--inputs', str(inputs.resolve()), '--inputs-sha256', inputs_pin,
        '--registry', str(registry_path.resolve()), '--registry-sha256', registry_pin, '--case', CASE,
        '--prepare-reference-only', '--child-work', str(work)]
    resource = supervise(command, work, timeout=900, rss_limit=12*1024**3)
    result = {'case': CASE, 'status': resource['status'], 'resources': resource, 'planned_cases': 1,
        'attempted_cases': int(resource.get('child_launched', False)), 'type_status': 'unknown',
        'usable_for_training': False, 'real_fit_allowed': False, 'encoder_forwards': 0, 'fit_runs': 0,
        'source_snapshot': 'NOT_RUN', 'source_grid': 'NOT_RUN', 'label_qualification': 'NOT_RUN',
        'reference_generation': 'NOT_RUN', 'reference_save': 'NOT_RUN', 'preparation': 'NOT_RUN',
        'pathology_confirmed_for_region': False, 'lesion_type_admission': False,
        'registry_sha256': registry_pin, 'inputs_sha256': inputs_pin,
        'forward_intent_exists': (work/'forward-intent.json').exists()}
    if resource['status'] == 'COMPLETED' and (work/'result.json').is_file(): result.update(json.loads((work/'result.json').read_text()))
    if result.get('reference_artifact'):
        try:
            artifact = result['reference_artifact']
            raw = snapshot(work/'source-grid-reference.npz', artifact['file_sha256'], 256*1024**2)
            target = output.parent/'source-grid-reference.npz'
            with target.open('xb') as f: f.write(raw)
            load_reference(target, artifact['file_sha256'], artifact['bindings'])
            artifact['persisted_and_reread'] = True
        except Exception:
            result['status'] = 'STOP_REFERENCE_PERSISTENCE'
    if (work/'child.log').is_file(): shutil.copyfile(work/'child.log', output.parent/'child.log')
    if resource['cleanup_confirmed']:
        try: shutil.rmtree(work); result['temporary_files_removed'] = True
        except OSError: result.update(status='STOP_CLEANUP', temporary_files_removed=False)
    result['succeeded_cases'] = int(result['status'] == 'EXPERT_TARGET_REFERENCE_TECHNICAL_PREPARATION_PASSED')
    if result.get('reference_artifact'):
        result['reference_artifact'].update(artifact_scope='VERIFIED_SOURCE_REFERENCE_ONLY',
            overall_preparation_passed=bool(result['succeeded_cases']), usable_for_model_execution=False)
    result['failed_cases'] = result['attempted_cases']-result['succeeded_cases']; result['not_run_cases'] = 1-result['attempted_cases']
    from p5_native_feature_input_preflight import file_sha
    result['implementation_sha256'] = {n: file_sha(ROOT/n) for n in ('experiments/p5_expert_target_input.py',
        'tests/test_p5_expert_target_input.py', 'experiments/neurovfm_lesion_feature_probe.py',
        'experiments/neurovfm_real_input_technical_probe.py', 'p5_download_and_prep_vs15.py', 'study_data.py', 'dicom_geometry.py')}
    with output.open('x') as f: json.dump(result, f, indent=2, allow_nan=False)
    print(json.dumps({k: result.get(k) for k in ('status', 'reference_generation', 'preparation', 'encoder_forwards')}))
    return 0 if result['succeeded_cases'] else 1


def main():
    for key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS',
                'NUMEXPR_NUM_THREADS', 'ITK_GLOBAL_DEFAULT_NUMBER_OF_THREADS'): os.environ[key] = '4'
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--inputs', type=Path, required=True); p.add_argument('--inputs-sha256', required=True)
    p.add_argument('--registry', type=Path, required=True); p.add_argument('--registry-sha256', required=True)
    p.add_argument('--case', required=True); p.add_argument('--prepare-reference-only', action='store_true', required=True)
    p.add_argument('--output', type=Path); p.add_argument('--child-work', type=Path, help=argparse.SUPPRESS)
    args = p.parse_args(); require(args.case == CASE and args.inputs_sha256 == INPUT_SHA, 'case_or_input_pin_not_authorized')
    require(len(args.registry_sha256) == 64 and all(c in '0123456789abcdef' for c in args.registry_sha256), 'external_registry_pin_required')
    if args.child_work: return child(args.child_work, args.inputs, args.inputs_sha256, args.registry, args.registry_sha256)
    require(args.output is not None, 'output_required')
    json_pin(args.registry, args.registry_sha256)
    return parent(args.output, args.inputs, args.inputs_sha256, args.registry, args.registry_sha256)


if __name__ == '__main__': raise SystemExit(main())
