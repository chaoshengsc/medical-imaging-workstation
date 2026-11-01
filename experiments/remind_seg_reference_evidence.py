"""Header-only fixed-cohort SEG mapping diagnostics, never reference admission."""
import argparse
import json
from pathlib import Path

import numpy as np

from dicom_geometry import (
    ORIENTATION_CONSISTENCY_ATOL,
    POSITION_ATOL_MM,
    SPACING_ATOL_MM,
    SPACING_RTOL,
    _is_orthonormal_iop,
    patient_coordinate,
)
from experiments import remind_mr_grid_evidence as grid
from experiments.remind_mr_input_preflight import HEADER_REPORT, HEADER_SHA, SEALED, frozen_inputs
from tumor_model_admission import dicom_fields_sequence_evidence

INPUT_REPORT = 'Annotation_Projects/remind-mr-preflight-20261101.json'
INPUT_SHA = '1e438feb7031b917aa96e48496f08481abbe09dd5f84a86734eb664e324c3db2'


def vector(value, size):
    result = np.asarray(value, dtype=float)
    grid.require(result.shape == (size,) and np.isfinite(result).all(), 'invalid_geometry_vector')
    return result


def macro(seg, frame, name):
    shared = getattr(seg, 'SharedFunctionalGroupsSequence', [])
    grid.require(len(shared) == 1, 'shared_groups_missing_or_ambiguous')
    per = getattr(frame, name, None)
    common = getattr(shared[0], name, None)
    grid.require(not (per is not None and common is not None), 'duplicated_functional_macro')
    sequence = per if per is not None else common
    grid.require(sequence is not None and len(sequence) == 1, 'functional_macro_missing_or_ambiguous')
    return sequence[0]


def frame_mapping(seg, frame, mr):
    ori = vector(macro(seg, frame, 'PlaneOrientationSequence').ImageOrientationPatient, 6)
    grid.require(_is_orthonormal_iop(ori), 'invalid_seg_direction')
    measures = macro(seg, frame, 'PixelMeasuresSequence')
    spacing = vector(measures.PixelSpacing, 2)
    grid.require(bool(np.all(spacing > 0)), 'invalid_seg_spacing')
    declared = {}
    for name in ('SliceThickness', 'SpacingBetweenSlices'):
        if hasattr(measures, name):
            value = float(getattr(measures, name))
            grid.require(np.isfinite(value) and value > 0, 'invalid_seg_declared_spacing')
            declared[name] = value
    position = vector(macro(seg, frame, 'PlanePositionSequence').ImagePositionPatient, 3)
    origins = np.asarray([d.ImagePositionPatient for d in mr], float)
    orientations = np.asarray([d.ImageOrientationPatient for d in mr], float)
    normals = np.cross(orientations[:, :3], orientations[:, 3:])
    normals /= np.linalg.norm(normals, axis=1)[:, None]
    offsets = position - origins
    distances = np.abs(np.sum(offsets * normals, axis=1))
    candidates = np.flatnonzero(distances <= POSITION_ATOL_MM)
    if len(candidates) != 1:
        return {'status': 'REJECTED', 'failure': 'missing_or_ambiguous_mr_plane',
                'candidate_count': len(candidates), 'off_plane_error_mm': float(distances.min()),
                'max_corner_error_mm': None, 'corner_status': 'NOT_RUN_NO_UNIQUE_PLANE',
                'seg_pixel_spacing_mm': spacing.tolist(), 'declared_seg_measures_mm': declared}
    index = int(candidates[0]); target = mr[index]
    target_ori = orientations[index]
    target_spacing = vector(target.PixelSpacing, 2)
    basis = np.column_stack((target_ori[:3]*target_spacing[1],
                             target_ori[3:]*target_spacing[0], normals[index]))
    xyz = np.linalg.solve(basis, offsets[index])
    col, row = (int(v) for v in np.rint(xyz[:2]))
    rows, cols = int(seg.Rows), int(seg.Columns)
    outside = row < 0 or col < 0 or row+rows > int(target.Rows) or col+cols > int(target.Columns)
    errors = []
    for r, c in ((0, 0), (0, cols-1), (rows-1, 0), (rows-1, cols-1)):
        actual = patient_coordinate(position, ori, spacing, r, c)
        expected = patient_coordinate(origins[index], target_ori, target_spacing, row+r, col+c)
        errors.append(float(np.linalg.norm(actual-expected)))
    result = {'mr_sorted_slice': index, 'crop_row_col': [row, col],
              'crop_shape': [rows, cols], 'candidate_count': len(candidates),
              'off_plane_error_mm': float(distances[index]), 'max_corner_error_mm': max(errors),
              'outside': bool(outside), 'declared_seg_measures_mm': declared,
              'seg_pixel_spacing_mm': spacing.tolist(), 'corner_status': 'COMPUTED',
              'status': 'MAPPED' if not outside and max(errors) <= POSITION_ATOL_MM else 'REJECTED'}
    if outside:
        result['failure'] = 'crop_outside_mr'
    elif max(errors) > POSITION_ATOL_MM:
        result['failure'] = 'corner_budget_exceeded'
    return result


def reference_evidence(seg, mr):
    series, sops = set(), set()
    def walk(node):
        for elem in node:
            if elem.keyword == 'ReferencedSOPInstanceUID':
                sops.add(str(elem.value))
            if elem.VR == 'SQ':
                for child in elem.value:
                    if hasattr(child, 'SeriesInstanceUID'):
                        series.add(str(child.SeriesInstanceUID))
                    walk(child)
    walk(seg)
    grid.require(series <= {str(mr[0].SeriesInstanceUID)}, 'source_series_mismatch')
    grid.require(sops <= {str(d.SOPInstanceUID) for d in mr}, 'source_sop_mismatch')
    return {'series_count': len(series), 'sop_count': len(sops),
            'state': 'HEADER_REFERENCES_MATCH_ONLY' if series or sops else 'MISSING_EXPLICIT_SOURCE_REFERENCES'}


def seg_pitch_evidence(seg, frames):
    """A centre-distance declaration is separate from nominal slice thickness."""
    grid.require(len(frames) >= 2, 'seg_pitch_insufficient_frames')
    positions, orientations, declared = [], [], []
    for frame in frames:
        positions.append(vector(macro(seg, frame, 'PlanePositionSequence').ImagePositionPatient, 3))
        ori = vector(macro(seg, frame, 'PlaneOrientationSequence').ImageOrientationPatient, 6)
        grid.require(_is_orthonormal_iop(ori), 'invalid_seg_direction')
        orientations.append(ori)
        measures = macro(seg, frame, 'PixelMeasuresSequence')
        grid.require(hasattr(measures, 'SpacingBetweenSlices'), 'seg_declared_pitch_missing')
        declared.append(float(measures.SpacingBetweenSlices))
    grid.require(all(np.allclose(ori, orientations[0], rtol=0, atol=ORIENTATION_CONSISTENCY_ATOL)
                     for ori in orientations), 'seg_pitch_direction_changes')
    normal = np.cross(orientations[0][:3], orientations[0][3:])
    normal /= np.linalg.norm(normal)
    projected = np.sort(np.asarray(positions) @ normal)
    gaps = np.diff(projected)
    grid.require(np.isfinite(declared).all() and np.all(np.asarray(declared) > SPACING_ATOL_MM),
                 'seg_declared_pitch_invalid')
    pitch = float(np.median(gaps))
    grid.require(np.all(gaps > SPACING_ATOL_MM), 'seg_pitch_duplicate_positions')
    grid.require(np.allclose(gaps, pitch, rtol=SPACING_RTOL, atol=SPACING_ATOL_MM),
                 'seg_pitch_irregular_or_discontinuous')
    grid.require(np.allclose(declared, declared[0], rtol=SPACING_RTOL, atol=SPACING_ATOL_MM),
                 'seg_declared_pitch_inconsistent')
    grid.require(np.allclose(declared, pitch, rtol=SPACING_RTOL, atol=SPACING_ATOL_MM),
                 'seg_declared_pitch_disagrees_with_positions')
    idx = np.arange(len(projected), dtype=float)
    centred = idx-idx.mean()
    fitted_slope = float(np.dot(centred, projected-projected.mean()) / np.dot(centred, centred))
    residual = float(np.abs(projected-(projected.mean()+centred*fitted_slope)).max())
    grid.require(residual <= POSITION_ATOL_MM, 'seg_pitch_full_stack_budget_exceeded')
    return {'state': 'SEG_CENTRE_PITCH_CONSISTENT', 'declared_values_mm': sorted(set(declared)),
            'observed_min_median_max_mm': [float(gaps.min()), pitch, float(gaps.max())],
            'max_fixed_normal_ls_residual_mm': residual, 'slice_thickness_used_as_pitch': False}


def seg_evidence(seg, mr, patient, item, mr_card):
    frames = list(getattr(seg, 'PerFrameFunctionalGroupsSequence', []))
    declared = int(getattr(seg, 'NumberOfFrames', 0))
    result = {'pairing_status': 'UNVERIFIED', 'geometry_status': 'REJECTED',
              'declared_frames': declared, 'functional_frames': len(frames),
              'frames': [{'frame': i, 'status': 'NOT_RUN'} for i in range(len(frames))],
              'mr_input_status': mr_card['status'], 'mr_input_upgraded': False,
              'budget_mm': POSITION_ATOL_MM, 'failures': [], 'runnable': False,
              'pixels_foreground_pathology': 'NOT_TESTED'}
    try:
        grid.check_identity([seg], patient, item, mr=False)
        grid.require(str(seg.StudyInstanceUID) == str(mr[0].StudyInstanceUID), 'seg_study_mismatch')
        grid.require(str(seg.FrameOfReferenceUID) == str(mr[0].FrameOfReferenceUID), 'seg_for_mismatch')
        result['references'] = reference_evidence(seg, mr)
    except (ValueError, AttributeError, TypeError) as exc:
        result['pairing_status'] = 'REJECTED'
        result['failures'].append(str(exc))
        return result
    try:
        grid.require(declared > 0 and declared == len(frames), 'frame_count_mismatch')
        grid.require(int(seg.Rows) > 0 and int(seg.Columns) > 0, 'invalid_seg_matrix')
        grid.require(str(seg.SegmentationType) == 'BINARY', 'unsupported_seg_type')
        numbers = [int(s.SegmentNumber) for s in seg.SegmentSequence]
        grid.require(len(numbers) == 1 and 1 <= numbers[0] <= 65535, 'unsupported_segments')
        analysis = grid.analyze_series(mr)
        grid.require(analysis.sort_indices is not None, 'mr_orientation_invalid')
        ordered = [mr[i] for i in analysis.sort_indices]
        occupied = []  # rectangles only; never allocate or inspect a segmentation mask
        for index, frame in enumerate(frames):
            card = {'frame': index, 'status': 'REJECTED'}
            try:
                sid = int(macro(seg, frame, 'SegmentIdentificationSequence').ReferencedSegmentNumber)
                grid.require(sid == numbers[0], 'frame_segment_mismatch')
                card.update(frame_mapping(seg, frame, ordered))
                if card['status'] == 'MAPPED':
                    z, (r, c), (h, w) = card['mr_sorted_slice'], card['crop_row_col'], card['crop_shape']
                    frame_sops = {str(e.value) for e in frame.iterall()
                                  if e.keyword == 'ReferencedSOPInstanceUID'}
                    grid.require(not frame_sops or frame_sops == {str(ordered[z].SOPInstanceUID)},
                                 'frame_explicit_sop_disagrees_with_geometry')
                    overlap = any(z == oz and r < rr+hh and rr < r+h and c < cc+ww and cc < c+w
                                  for oz, rr, cc, hh, ww in occupied)
                    grid.require(not overlap, 'duplicate_or_overlapping_frame')
                    occupied.append((z, r, c, h, w))
            except (ValueError, AttributeError, TypeError, np.linalg.LinAlgError) as exc:
                card.update(status='REJECTED', failure=str(exc))
                if str(exc) == 'frame_explicit_sop_disagrees_with_geometry':
                    result['pairing_status'] = 'REJECTED'
            result['frames'][index] = card
        try:
            result['seg_pitch'] = seg_pitch_evidence(seg, frames)
            if all(c['status'] == 'MAPPED' for c in result['frames']):
                mapped_indices = sorted(c['mr_sorted_slice'] for c in result['frames'])
                grid.require(bool(np.all(np.diff(mapped_indices) == 1)), 'seg_mapping_not_continuous')
                result['geometry_status'] = 'GEOMETRICALLY_COMPATIBLE_ONLY'
        except (ValueError, AttributeError, TypeError) as exc:
            result['failures'].append(str(exc))
            result['seg_pitch'] = {'state': 'REJECTED_OR_UNDETERMINED', 'failure': str(exc)}
            for card in result['frames']:
                if card['status'] == 'MAPPED':
                    card.update(status='REJECTED', local_plane_mapping_status='MAPPED', failure=str(exc))
        result['segment_number'] = numbers[0]
        result['frame_completeness'] = 'DECLARED_COUNT_ONLY_NOT_ORIGINAL_ANATOMICAL_COMPLETENESS'
    except (ValueError, AttributeError, TypeError) as exc:
        result['failures'].append(str(exc))
    result['frame_status_counts'] = {s: sum(c['status'] == s for c in result['frames'])
                                     for s in sorted({c['status'] for c in result['frames']})}
    return result


def sequence_card(mr, item):
    hints = [dicom_fields_sequence_evidence(series_description=str(getattr(d, 'SeriesDescription', '')),
              contrast_bolus_agent=str(getattr(d, 'ContrastBolusAgent', ''))) for d in mr]
    return {'state': 'UNKNOWN', 'basis': 'HEADER_AND_CATALOG_HINTS_ONLY',
            'header_count': len(mr), 'header_text_record_digests': sorted({h.record_digest for h in hints}),
            'description_matches_frozen_manifest': all(str(getattr(d, 'SeriesDescription', '')) ==
                                                       item['series_description'] for d in mr),
            'contrast_agent_present_count': sum(bool(str(getattr(d, 'ContrastBolusAgent', '')).strip()) for d in mr),
            'case_bound_independent_acquisition_record': 'MISSING',
            'author_record_scope': 'GENERIC_CONVERSION_LINEAGE_NOT_CASE_BOUND_SEQUENCE_CONFIRMATION',
            'manifest_scope': 'PINNED_SERIES_CATALOG_DESCRIPTION_NOT_INDEPENDENT_PROTOCOL_RECORD',
            'model_qualification_called': False}


def build_report(root):
    root = root.resolve()
    pinned = frozen_inputs(root)
    grid.require(grid.digest_file(grid.local_file(root, INPUT_REPORT)) == INPUT_SHA, 'input_report_pin_mismatch')
    grid.require(grid.build_report(root) == pinned, 'source_header_report_mismatch')
    base = root / 'Annotation_Projects/remind-glioma-batch15'
    manifest = json.loads((base/'manifest.json').read_text())
    ledger = json.loads((base/'transfer_ledger.json').read_text())['series']
    cards = []
    for entry, expected in zip(manifest['cases'], pinned['cards'], strict=True):
        patient = entry['patient_id']
        grid.require(patient == expected['case'], 'cohort_order_mismatch')
        loaded = {}
        for modality in ('MR', 'SEG'):
            item = next(s for s in entry['series'] if s['modality'] == modality)
            path = grid.local_file(root, f'Annotation_Projects/remind-glioma-batch15/series-zips/{patient}/{modality}.zip')
            loaded[modality] = (grid.archive_headers(path, item, ledger[item['series_instance_uid']])[0], item)
        mr, mi = loaded['MR']; segs, si = loaded['SEG']
        card = seg_evidence(segs[0], mr, patient, si, expected['mr'])
        card['case'] = patient
        card['sequence'] = sequence_card(mr, mi)
        cards.append(card)
    summary = {'denominator': len(cards), 'seg_declared_frames': sum(c['declared_frames'] for c in cards),
               'seg_functional_frames': sum(c['functional_frames'] for c in cards),
               'mapped_frames': sum(f['status'] == 'MAPPED' for c in cards for f in c['frames']),
               'rejected_frames': sum(f['status'] == 'REJECTED' for c in cards for f in c['frames']),
               'not_run_frames': sum(f['status'] == 'NOT_RUN' for c in cards for f in c['frames']),
               'geometry_compatible_cases': sum(c['geometry_status'] == 'GEOMETRICALLY_COMPATIBLE_ONLY' for c in cards),
               'seg_pairing_unverified': sum(c['pairing_status'] == 'UNVERIFIED' for c in cards),
               'sequence_unknown': sum(c['sequence']['state'] == 'UNKNOWN' for c in cards)}
    return {'schema': 'remind-seg-reference-header-evidence-v1', 'cards': cards, 'summary': summary,
            'input_pins': {**grid.PINS, HEADER_REPORT: HEADER_SHA, INPUT_REPORT: INPUT_SHA, **SEALED},
            'frozen_preflight': {'PASS': 1, 'FAILED': 1, 'NOT_RUN': 1, 'rerun': False},
            'scope': 'HEADERS_ONLY_NO_SEG_PIXELS_NO_SCORING_NO_ADMISSION',
            'implementation_sha256': {name: grid.digest_file(Path(__file__).resolve().parents[1]/name)
                for name in ('experiments/remind_seg_reference_evidence.py',
                             'tests/test_remind_seg_reference_evidence.py',
                             'experiments/remind_mr_grid_evidence.py', 'dicom_geometry.py',
                             'tumor_model_admission.py')},
            'sequence_source_review': {
                'local_handoff_commit': 'f0185e0',
                'pinned_manifest': 'TCIA_SERIES_DESCRIPTION_ONLY',
                'case_bound_protocol_evidence': 'NOT_ESTABLISHED',
                'public_refresh_20261101': 'GITHUB_CACHE_MISS_AND_TCIA_HTTP500',
                'public_refresh_establishes_case_level_evidence': False}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    grid.require(not args.output.exists() and not args.output.is_symlink(), 'output_exists')
    report = build_report(args.root)
    with args.output.open('x') as f:
        json.dump(report, f, indent=2, allow_nan=False)
        f.write('\n')
    print(json.dumps(report['summary']))


if __name__ == '__main__':
    main()
