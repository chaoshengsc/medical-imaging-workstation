"""Frozen ReMIND header evidence, never input/sequence/model admission.

ZIP hashes cover compressed archives, not independent publisher authentication.
Only DICOM headers and small ROI metadata are parsed; pixels are never decoded.
"""
import argparse
import csv
import hashlib
import io
import json
import re
import zipfile
from pathlib import Path, PurePosixPath

import numpy as np
import pydicom
from pydicom.uid import MRImageStorage, SegmentationStorage

from dicom_geometry import (
    analyze_series,
    bounded_mr_grid_fit,
    patient_coordinate,
    series_fingerprint,
)

SCHEMA = 'research_mr_grid_v1'
CASES = (2, 8, 10, 13, 15, 18, 20, 22, 25, 28, 34, 37, 45, 50, 59)
PINS = {
    'Annotation_Projects/remind-glioma-batch15/manifest.json': 'cb588eb1894301d4ce88ed1fe401a5f87cc25d2d7e1371029d1c57c8be8d3b5e',
    'Annotation_Projects/classification-prototype-45/cohort.json': '616f3ba2bbeedaf50d7f8ee27c4dd453eea32436111a1849195a2fdb2473c218',
    'Annotation_Projects/remind-glioma-batch15/transfer_ledger.json': '22912bb311eaa99b919c8002ff6670e00983e4519fee0a745196ba9311116eeb',
}
PROVENANCE = ('OriginalAttributesSequence', 'ContributingEquipmentSequence',
              'DerivationImageSequence', 'SourceImageSequence', 'ReferencedImageSequence',
              'ReferencedSeriesSequence', 'ConversionSourceAttributesSequence',
              'SourceInstanceSequence', 'SoftwareVersions')


def require(condition, code):
    if not condition:
        raise ValueError(code)


def digest_file(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def digest_value(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def local_file(root, relative):
    relative = Path(relative)
    require(not relative.is_absolute() and '..' not in relative.parts, 'unsafe_source_path')
    path = root / relative
    require(not any(p.is_symlink() for p in [path, *path.parents] if p != root.parent),
            'source_symlink')
    require(path.is_file(), 'source_missing')
    return path


def archive_headers(path, item, ledger):
    """Validate both size ledgers + CSV mapping before header streaming."""
    require(ledger['status'] == 'complete', 'incomplete_transfer')
    require(path.stat().st_size == ledger['zip_bytes'], 'zip_size_mismatch')
    require(digest_file(path) == ledger['sha256'], 'zip_sha256_mismatch')
    with zipfile.ZipFile(path) as z:
        files = z.infolist()
        # Frozen TCIA packages are flat; reject every directory before member I/O.
        require(not any(x.is_dir() for x in files), 'zip_directory_rejected')
        names = [x.filename for x in files]
        require(len(names) == len(set(names)), 'duplicate_zip_member')
        require(all(not PurePosixPath(n).is_absolute() and '..' not in PurePosixPath(n).parts
                    and '\\' not in n for n in names), 'unsafe_zip_member')
        require(all((x.external_attr >> 16) & 0o170000 != 0o120000 for x in files),
                'zip_symlink')
        dcms = [x for x in files if x.filename.lower().endswith('.dcm')]
        csvs = [x for x in files if x.filename.lower().endswith('.csv')]
        require(len(files) == len(dcms) + 1 and len(csvs) == 1, 'unexpected_zip_inventory')
        require(len(dcms) == item['image_count'] == ledger['dicom_count'], 'dicom_count_mismatch')
        require(sum(x.file_size for x in dcms) == item['official_uncompressed_bytes'],
                'dicom_bytes_mismatch')
        require(sum(x.file_size for x in files) == ledger['uncompressed_bytes'],
                'all_member_bytes_mismatch')
        require(sum(x.file_size for x in files) < 600 * 1024**2
                and csvs[0].file_size < 1024**2, 'archive_size_limit')
        rows = list(csv.DictReader(io.StringIO(z.read(csvs[0]).decode('utf-8-sig'))))
        mapped = [PurePosixPath(r['Filename']).name for r in rows]
        bases = [PurePosixPath(x.filename).name for x in dcms]
        require(len(mapped) == len(set(mapped)) == len(bases) == len(set(bases))
                and set(mapped) == set(bases), 'csv_name_mapping')
        require(all(re.fullmatch(r'[0-9a-fA-F]{32}', r['MD5Hash']) for r in rows), 'csv_md5_format')
        headers = []
        for info in dcms:
            with z.open(info) as stream:
                ds = pydicom.dcmread(stream, stop_before_pixels=True)
            require('PixelData' not in ds, 'pixel_data_retained')
            headers.append(ds)
    return headers, {'zip_sha256': ledger['sha256'], 'dicom_count': len(dcms),
                     'dicom_bytes': item['official_uncompressed_bytes'],
                     'all_member_bytes': ledger['uncompressed_bytes'], 'csv_name_mapping': 'MATCHED',
                     'per_member_md5_unverified': True, 'publisher_authentication': 'UNVERIFIED'}


def check_identity(headers, patient, item, *, mr):
    require(len(headers) == item['image_count'], 'dicom_count_mismatch')
    require(bool(headers), 'empty_headers')
    for ds in headers:
        for field, expected in [('PatientID', patient), ('StudyInstanceUID', item['study_instance_uid']),
                                ('SeriesInstanceUID', item['series_instance_uid']),
                                ('Modality', item['modality'])]:
            require(str(getattr(ds, field, '')) == expected, 'identity_' + field)
        require(str(getattr(ds, 'SOPClassUID', '')) == str(MRImageStorage if mr else SegmentationStorage),
                'unsupported_sop_class')
        if mr:
            require(int(getattr(ds, 'NumberOfFrames', 1)) == 1, 'not_classic_single_frame')
    fors = {str(getattr(d, 'FrameOfReferenceUID', '')) for d in headers}
    require(len(fors) == 1 and '' not in fors, 'identity_FrameOfReferenceUID')
    sops = [str(getattr(d, 'SOPInstanceUID', '')) for d in headers]
    require(all(sops) and len(set(sops)) == len(sops), 'duplicate_or_missing_sop')
    return {'patient_study_series_matched': True, 'for_nonempty_consistent': True,
            'for_independent_truth': 'UNVERIFIED', 'identity_sha256': digest_value([
                patient, item['study_instance_uid'], item['series_instance_uid'], sorted(fors), sorted(sops)])}


def grid_card(headers, patient, item):
    """Header diagnosis only. Invalid identity never reaches geometry routines."""
    result = {'status': 'REJECTED', 'identity': None, 'product_full_grid': False,
              'bounded_geometry': False, 'failures': []}
    try:
        result['identity'] = check_identity(headers, patient, item, mr=True)
        shapes = {(int(d.Rows), int(d.Columns)) for d in headers}
        require(len(shapes) == 1 and min(next(iter(shapes))) > 0, 'mixed_matrix')
        rows, cols = next(iter(shapes))
        analysis = analyze_series(headers, frame_shape=(rows, cols))
        require(analysis.sort_indices is not None and analysis.inplane_spacing_valid,
                'invalid_orientation_or_spacing')
        ordered = [headers[i] for i in analysis.sort_indices]
        result['source_geometry_sha256'] = series_fingerprint(ordered, (len(headers), rows, cols))
        result['input_reordered'] = analysis.sort_indices != tuple(range(len(headers)))
        result['product_full_grid'] = analysis.uniform_z_geometry_valid
        iop = np.asarray(ordered[0].ImageOrientationPatient, float)
        normal = np.cross(iop[:3], iop[3:]); normal /= np.linalg.norm(normal)
        pos = np.asarray([d.ImagePositionPatient for d in ordered], float)
        gaps = np.diff(pos @ normal)
        require(np.isfinite(gaps).all() and len(gaps) > 0 and np.all(gaps > 0), 'invalid_positions')
        pitch = float(np.median(gaps))
        idx = np.arange(len(pos), dtype=float)
        projected = pos @ normal
        slope = float(np.dot(idx - idx.mean(), projected - projected.mean()) /
                      np.dot(idx - idx.mean(), idx - idx.mean()))
        origin = (pos - projected[:, None] * normal).mean(0) + normal * (projected.mean() - slope * idx.mean())
        corners = ((0, 0), (0, cols-1), (rows-1, 0), (rows-1, cols-1))
        def errors(base, step):
            origin_errors, corner_errors = [], []
            for z, ds in enumerate(ordered):
                fitted = base + normal * step * z
                origin_errors.append(float(np.linalg.norm(pos[z] - fitted)))
                for r, c in corners:
                    actual = patient_coordinate(ds.ImagePositionPatient, ds.ImageOrientationPatient,
                                                ds.PixelSpacing, r, c)
                    expected = patient_coordinate(fitted, iop, ordered[0].PixelSpacing, r, c)
                    corner_errors.append(float(np.linalg.norm(actual - expected)))
            return {'max_origin_error_mm': max(origin_errors), 'max_corner_error_mm': max(corner_errors)}
        declared = [float(d.SpacingBetweenSlices) if hasattr(d, 'SpacingBetweenSlices') else None for d in ordered]
        thickness = [float(d.SliceThickness) if hasattr(d, 'SliceThickness') else None for d in ordered]
        require(all(v is None or np.isfinite(v) for v in declared + thickness), 'nonfinite_spacing_metadata')
        result['geometry'] = {'shape_zyx': [len(headers), rows, cols],
                              'gap_min_median_max_mm': [float(gaps.min()), pitch, float(gaps.max())],
                              'declared_spacing_values_mm': sorted({v for v in declared if v is not None}),
                              'declared_spacing_missing': declared.count(None),
                              'slice_thickness_values_mm': sorted({v for v in thickness if v is not None}),
                              'slice_thickness_missing': thickness.count(None),
                              'product_grid_errors': errors(pos[0], pitch),
                              'fixed_normal_ls_diagnostic': errors(origin, slope)}
        try:
            bounded_mr_grid_fit(ordered, (len(headers), rows, cols))
            result['bounded_geometry'] = True
            result['status'] = 'HEADER_GEOMETRY_ONLY'
        except ValueError as exc:
            result['failures'].append(str(exc))
        result['provenance_presence_counts'] = {k: sum(hasattr(d, k) for d in headers) for k in PROVENANCE}
        result['posda_file_meta_count'] = sum(str(getattr(getattr(d, 'file_meta', None),
                                                              'SourceApplicationEntityTitle', '')) == 'POSDA' for d in headers)
        result['posda_implementation_version_05_count'] = sum(
            str(getattr(getattr(d, 'file_meta', None), 'ImplementationVersionName', '')) == '0.5'
            for d in headers)
        result['original_conversion_version'] = 'UNVERIFIED_POSDA_IS_NOT_SLICER_VERSION'
    except (ValueError, TypeError, AttributeError, OverflowError) as exc:
        result['failures'].append(str(exc))
    return result


def seg_card(headers, patient, item, mr):
    result = {'pairing_status': 'UNVERIFIED', 'failures': [], 'pixels_frames_and_pathology': 'NOT_TESTED'}
    try:
        check_identity(headers, patient, item, mr=False)
        require(str(headers[0].StudyInstanceUID) == str(mr[0].StudyInstanceUID), 'seg_study_mismatch')
        require(str(headers[0].FrameOfReferenceUID) == str(mr[0].FrameOfReferenceUID), 'seg_for_mismatch')
        refs_series, refs_sop = set(), set()
        for ds in headers:
            for elem in ds.iterall():
                if elem.keyword == 'SeriesInstanceUID':
                    refs_series.add(str(elem.value))
                elif elem.keyword == 'ReferencedSOPInstanceUID':
                    refs_sop.add(str(elem.value))
        refs_series.discard(item['series_instance_uid'])
        require(refs_series <= {str(mr[0].SeriesInstanceUID)}, 'seg_source_series_mismatch')
        require(refs_sop <= {str(d.SOPInstanceUID) for d in mr}, 'seg_source_sop_mismatch')
        result['explicit_source_series_count'] = len(refs_series)
        result['explicit_source_sop_count'] = len(refs_sop)
        result['reference_state'] = 'PRESENT_NOT_FRAME_VERIFIED' if refs_series or refs_sop else 'MISSING_EXPLICIT_SOURCE_REFERENCES'
    except (ValueError, AttributeError) as exc:
        result['pairing_status'] = 'REJECTED'
        result['failures'].append(str(exc))
    return result


def build_report(root):
    root = root.resolve()
    loaded = {}
    for name, pin in PINS.items():
        path = local_file(root, name)
        require(digest_file(path) == pin, 'pinned_metadata_mismatch')
        loaded[name] = json.loads(path.read_text())
    manifest, cohort, ledger = loaded.values()
    cases = manifest['cases']
    require([c['patient_id'] for c in cases] == [f'ReMIND-{i:03}' for i in CASES], 'frozen_cohort_mismatch')
    cards = []
    for case in cases:
        patient = case['patient_id']
        recs = [r for r in cohort['records'] if r['patient_id'] == patient]
        require(len(recs) == 1, 'roi_cohort_identity')
        record = recs[0]
        roi = local_file(root, record['path'])
        require(roi.stat().st_size == record['bytes'] and digest_file(roi) == record['sha256'], 'roi_digest_mismatch')
        with zipfile.ZipFile(roi) as z:
            require(z.getinfo('metadata_bytes.npy').file_size < 200000, 'metadata_size_limit')
            with z.open('metadata_bytes.npy') as stream:
                raw = np.load(stream, allow_pickle=False)
            require(raw.dtype == np.uint8 and raw.ndim == 1, 'metadata_encoding')
            metadata = json.loads(raw.tobytes())
        require(metadata['patient_id'] == patient, 'roi_patient_mismatch')
        data, archives = {}, {}
        for modality in ('MR', 'SEG'):
            items = [s for s in case['series'] if s['modality'] == modality]
            require(len(items) == 1, 'manifest_series_count')
            item = items[0]; entry = ledger['series'][item['series_instance_uid']]
            require(entry['patient_id'] == patient and entry['modality'] == modality, 'ledger_identity')
            require(entry['sha256'] == metadata[modality.lower() + '_zip_sha256'], 'roi_archive_digest')
            path = local_file(root, f'Annotation_Projects/remind-glioma-batch15/series-zips/{patient}/{modality}.zip')
            headers, archives[modality] = archive_headers(path, item, entry)
            check_identity(headers, patient, item, mr=modality == 'MR')
            data[modality] = (headers, item)
        mr, mi = data['MR']; seg, si = data['SEG']
        grid = grid_card(mr, patient, mi)
        require(grid['identity'] is not None, 'mr_identity_failed')
        cards.append({'case': patient, 'archives': archives, 'mr': grid,
                      'seg': seg_card(seg, patient, si, mr), 'sequence_qualification_unverified': True,
                      'runnable': False})
    return {'schema': SCHEMA, 'metadata_pins': PINS, 'cards': cards,
            'summary': {'denominator': len(cards), 'source_identity_matched': len(cards),
                        'archives_checked': len(cards)*2,
                        'mr_headers': sum(c['archives']['MR']['dicom_count'] for c in cards),
                        'bounded_geometry': sum(c['mr']['bounded_geometry'] for c in cards),
                        'product_full_grid': sum(c['mr']['product_full_grid'] for c in cards),
                        'rejected': [c['case'] for c in cards if c['mr']['status'] == 'REJECTED'],
                        'seg_unverified': sum(c['seg']['pairing_status'] == 'UNVERIFIED' for c in cards)},
            'frozen_preflight': {'PASS': 1, 'FAILED': 1, 'NOT_RUN': 1, 'rerun': False},
            'scope': 'HEADERS_ONLY_NO_PIXEL_DECODE_NO_ADMISSION_NO_MODEL'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = build_report(args.root)
    # No overwrite, no automatic output directory creation.
    with args.output.open('x') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps(report['summary'], sort_keys=True))


if __name__ == '__main__':
    main()
