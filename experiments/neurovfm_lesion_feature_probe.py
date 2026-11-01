"""Single-case CPU token feature probe; unknown type, no clinical inference."""
import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CASE = 'VS-SEG-203'
CANDIDATE = ROOT/'Annotation_Projects/goal-20261024/P4-vs-seg-pkg00-203/VS-SEG-203_bound_candidate.npz'
CANDIDATE_SHA = '9a367ec6afbbd8ca156e1500e05d659319e98caf366f37299e9b8ca572eae11d'
SOURCE = ROOT/'Annotation_Projects/neurovfm-static-20260923/source'
DICOM = ROOT/'Annotation_Projects/vs-seg-test-20260923/rtutils-dicom/case_203/T1'
HUB = Path.home()/'.cache/huggingface/hub'
ENCODER = HUB/'models--mlinslab--neurovfm-encoder/snapshots/d5194fc70a162185f8ef062e362bd522a35312a9/pytorch_model.bin'
HEAD = HUB/'models--mlinslab--neurovfm-dx-mri/snapshots/628b661744482e528374d9c9ef1b54aded3d4c6e/pytorch_model.bin'
WHEEL = ROOT/'Annotation_Projects/neurovfm-static-20260923/dependency-source/positional_encodings-6.0.3-py3-none-any.whl'
PATCH = (4, 16, 16)
CASE240_SHA = 'ce900c6f62aece1030db878352b2e006078df748dd05deb5e358d7d0da30e8c0'
VARIANT = 'LESION_TOKEN_RECOVERY_RESEARCH_VARIANT'
SUPPORT_CONTRACT = 'SOURCE_VOXEL_SUPPORT_PATCH_COVERAGE_V2'
ORACLE_ERROR_MM = 1e-7
OUTWARD_PAD_AXIS_MM = 5e-7
NUMERICAL_BOUND_MM = 1e-6
REVIEWED_PREFLIGHT_SHA = '7e3a4bdc3cb2edcf70bd64ff1a98093d6eb051898f5f1315556abbecfedb04dc'
FEATURE_KIND = 'RESEARCH_LESION_TOKEN_FEATURES_NOT_CLASSIFICATION'
FEATURE_BINDINGS = {'reviewed_preflight', 'candidate', 'mask', 'source_binding', 'source_geometry',
                    'processed_geometry', 'encoder', 'official_source', 'normalization_config',
                    'implementation', 'token_coordinates', 'selected_patch_values'}


def activate_case(case):
    global CASE, CANDIDATE, CANDIDATE_SHA, DICOM
    require(case in ('VS-SEG-203', 'VS-SEG-240'), 'unsupported_case')
    CASE = case
    if case == 'VS-SEG-203':
        CANDIDATE = ROOT/'Annotation_Projects/goal-20261024/P4-vs-seg-pkg00-203/VS-SEG-203_bound_candidate.npz'
        CANDIDATE_SHA = '9a367ec6afbbd8ca156e1500e05d659319e98caf366f37299e9b8ca572eae11d'
        DICOM = ROOT/'Annotation_Projects/vs-seg-test-20260923/rtutils-dicom/case_203/T1'
    else:
        CANDIDATE = ROOT/'Annotation_Projects/goal-20261024/P4-vs-seg-pkg01-240/VS-SEG-240_bound_candidate.npz'
        CANDIDATE_SHA = CASE240_SHA
        DICOM = ROOT/'Annotation_Projects/vs-seg-test-20260923/rtutils-dicom/case_240/T1'


class ProbeRejected(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise ProbeRejected(code)


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest()


def array_digest(array):
    import numpy as np
    return hashlib.sha256(np.ascontiguousarray(array).tobytes()).hexdigest()


def validate_headers(headers, expected):
    require(bool(headers), 'empty_source')
    for field in ('PatientID', 'StudyInstanceUID', 'SeriesInstanceUID', 'FrameOfReferenceUID'):
        require(bool(expected[field]) and all(str(getattr(d, field, '')) == expected[field]
                                              for d in headers), 'source_identity_' + field)
    sops = [str(getattr(d, 'SOPInstanceUID', '')) for d in headers]
    require(all(sops) and len(set(sops)) == len(sops), 'source_sop_identity')


def physical_affine(image):
    import numpy as np
    affine = np.eye(4)
    affine[:3, :3] = np.asarray(image.GetDirection()).reshape(3, 3) @ np.diag(image.GetSpacing())
    affine[:3, 3] = image.GetOrigin()
    return affine


def verify_loaded_lattice(source_affine, loaded_affine, shape_zyx):
    import itertools

    import numpy as np
    require(np.asarray(loaded_affine).shape == (4, 4) and np.isfinite(loaded_affine).all(), 'invalid_loaded_affine')
    corners = np.array([(*c, 1) for c in itertools.product(*[(0, int(n)-1) for n in shape_zyx[::-1]])])
    errors = np.linalg.norm((corners @ (source_affine-loaded_affine).T)[:, :3], axis=1)
    require(bool((errors <= .001).all()), 'loaded_patient_lattice_mismatch')
    return float(errors.max())


def token_partition(mask_zyx, source_affine, processed_affine, processed_size_xyz, view, coords):
    """Assign source candidate voxel centres to retained patch footprints.

    Patch cells cover voxel indices [-.5, size-.5). No inverse mask claim is made.
    """
    import numpy as np
    mask = np.asarray(mask_zyx)
    require(mask.ndim == 3 and mask.dtype == np.uint8 and np.isin(mask, (0, 1)).all(), 'invalid_mask')
    require(bool(mask.any()), 'empty_mask')
    for a in (source_affine, processed_affine):
        a = np.asarray(a)
        require(a.shape == (4, 4) and np.isfinite(a).all() and np.allclose(a[3], [0, 0, 0, 1]), 'invalid_transform')
        require(abs(np.linalg.det(a[:3, :3])) > 1e-9, 'singular_transform')
    require(view in (0, 1, 2), 'invalid_view')
    coords = np.asarray(coords)
    require(coords.ndim == 2 and coords.shape[1] == 3 and np.issubdtype(coords.dtype, np.integer), 'invalid_token_coords')
    require(len({tuple(c) for c in coords}) == len(coords), 'duplicate_token_coords')
    # Transform source native XYZ centres through LPS into official cropped XYZ.
    source_xyz = np.argwhere(mask)[:, ::-1]
    mapping = np.linalg.solve(processed_affine, source_affine)
    mapped = np.c_[source_xyz, np.ones(len(source_xyz))] @ mapping.T
    xyz = mapped[:, :3]
    size = np.asarray(processed_size_xyz)
    require(size.shape == (3,) and np.all(size > 0), 'invalid_processed_size')
    require(bool(((xyz >= -.5) & (xyz < size-.5)).all()), 'candidate_outside_official_crop')
    # Official transpose_to_dhw operates on ZYX with one explicit permutation.
    permutation = ((0, 1, 2), (1, 0, 2), (2, 1, 0))[view]
    dhw = xyz[:, ::-1][:, permutation]
    volume_dhw = size[::-1][list(permutation)]
    require(bool((volume_dhw % PATCH == 0).all()), 'patch_grid_not_integral')
    require(bool(((coords >= 0) & (coords < volume_dhw // PATCH)).all()), 'token_coords_outside_grid')
    footprints = {tuple(c) for c in np.floor((dhw+.5)/PATCH).astype(int)}
    lesion = np.array([i for i, c in enumerate(coords) if tuple(c) in footprints], dtype=int)
    require(len(lesion) > 0, 'no_candidate_token_intersection')
    # Predeclared control: first lexicographic retained tokens outside ALL lesion footprints.
    controls = sorted((i for i, c in enumerate(coords) if tuple(c) not in footprints), key=lambda i: tuple(coords[i]))
    require(len(controls) >= len(lesion), 'insufficient_control_tokens')
    control = np.asarray(controls[:len(lesion)], dtype=int)
    validate_groups(lesion, control)
    rounding_error = np.linalg.norm((xyz-np.rint(xyz)) @ np.asarray(processed_affine)[:3, :3].T, axis=1)
    max_error_bound = .5 * np.linalg.norm(np.asarray(processed_affine)[:3, :3], axis=0).sum()
    require(float(rounding_error.max()) <= max_error_bound + 1e-6, 'assignment_error_bound_exceeded')
    return lesion, control, {'source_candidate_voxels': len(source_xyz), 'retained_tokens': len(coords),
        'candidate_footprints_before_background_filter': len(footprints), 'lesion_tokens': len(lesion),
        'control_tokens': len(control), 'token_patch_dhw': list(PATCH), 'official_view': int(view),
        'processed_size_xyz': size.tolist(), 'source_to_processed_index_matrix': mapping.tolist(),
        'max_centre_rounding_error_mm': float(rounding_error.max()),
        'conservative_rounding_error_bound_mm': float(max_error_bound),
        'candidate_tokens_dropped_by_background_filter': len(footprints)-len(lesion),
        'voxelwise_inverse_available': False, 'assignment': 'SOURCE_VOXEL_CENTRES_TO_PATCH_CELLS',
        'control_policy': 'FIRST_LEXICOGRAPHIC_RETAINED_NONOVERLAPPING_EQUAL_COUNT',
        'control_is_clinically_normal': 'UNVERIFIED'}


def validate_groups(lesion, control):
    require(len(lesion) > 0 and len(lesion) == len(control), 'invalid_group_sizes')
    require(len(set(lesion)) == len(lesion) and len(set(control)) == len(control), 'duplicate_group_indices')
    require(not set(lesion) & set(control), 'control_overlap')


def read_source_limited(path, worker_counts):
    """Limit only this research call; preserve the product reader implementation."""
    from unittest.mock import patch

    import study_data

    original_pool = study_data.ThreadPoolExecutor
    def limited_pool(*args, **kwargs):
        requested = kwargs.get('max_workers', 4)
        require(not args and isinstance(requested, int) and requested > 0, 'unsupported_reader_pool_call')
        kwargs['max_workers'] = min(requested, 4)
        worker_counts.append(kwargs['max_workers'])
        return original_pool(**kwargs)
    with patch.object(study_data, 'ThreadPoolExecutor', side_effect=limited_pool):
        return study_data.read_series_directory(path)


def validated_candidate(reader_workers=None):
    import numpy as np
    import pydicom

    from tumor_model_admission import default_vs_t1_candidate_identity_provider
    from vs_seg_t1_adapter import prepare_vs_t1_image
    from vs_seg_t1_worker import load_bound_candidate_npz

    require(digest(CANDIDATE) == CANDIDATE_SHA, 'candidate_sha_mismatch')
    counts = reader_workers if reader_workers is not None else []
    series_set = read_source_limited(str(DICOM), counts).series
    require(bool(counts) and max(counts) <= 4, 'reader_worker_limit_not_proven')
    require(len(series_set) == 1, 'source_series_count')
    series = series_set[0]
    identity = default_vs_t1_candidate_identity_provider(series)
    require(identity is not None, 'candidate_identity_provider_rejected')
    card, request = identity
    # The provider verifies the frozen pairing manifest incl. FoR; explicitly
    # require every file to share its first verified source identity as well.
    expected = {f: str(getattr(series.datasets[0], f, '')) for f in
                ('PatientID', 'StudyInstanceUID', 'SeriesInstanceUID', 'FrameOfReferenceUID')}
    require(expected['PatientID'] == CASE, 'wrong_fixed_case')
    headers = [pydicom.dcmread(p, stop_before_pixels=True) for p in sorted(DICOM.glob('*.dcm'))]
    validate_headers(headers, expected)
    prepared = prepare_vs_t1_image(request, series)  # preprocessing only, never KCL forward
    candidate = load_bound_candidate_npz(CANDIDATE, card, series, request=request, prepared=prepared)
    require(candidate.type_status == 'unknown' and candidate.candidate_origin == 'attested_vs_t1_worker', 'candidate_origin_or_type')
    require(not candidate.mask_zyx.flags.writeable, 'candidate_not_readonly')
    require(np.count_nonzero(candidate.mask_zyx) == (8449 if CASE == 'VS-SEG-203' else 13460), 'candidate_foreground_changed')
    return series, candidate


def recover_token_selection(full_values, full_coords, default_values, default_coords, lesion_coords):
    """Change only token selection; retain exact official default patch values."""
    import numpy as np
    full_values, default_values = np.asarray(full_values), np.asarray(default_values)
    full_coords, default_coords, lesion_coords = map(np.asarray, (full_coords, default_coords, lesion_coords))
    require(full_values.ndim == default_values.ndim == 2 and full_values.shape[1] == default_values.shape[1], 'patch_value_shape')
    require(len(full_values) == len(full_coords) and len(default_values) == len(default_coords), 'patch_count_mismatch')
    require(full_coords.ndim == default_coords.ndim == lesion_coords.ndim == 2
            and all(c.shape[1] == 3 and np.issubdtype(c.dtype, np.integer)
                    for c in (full_coords, default_coords, lesion_coords)), 'recovery_coords_invalid')
    lookup = {tuple(c): i for i, c in enumerate(full_coords)}
    require(len(lookup) == len(full_coords) and len({tuple(c) for c in default_coords}) == len(default_coords), 'recovery_duplicate_coords')
    require(len(lesion_coords) > 0, 'recovery_empty_lesion')
    require(all(tuple(c) in lookup for c in default_coords), 'default_coord_missing_from_full')
    default_indices = np.array([lookup[tuple(c)] for c in default_coords], dtype=int)
    matched = full_values[default_indices]
    require(matched.dtype == default_values.dtype and matched.shape == default_values.shape
            and matched.tobytes() == default_values.tobytes(), 'default_patch_values_changed')
    require(all(tuple(c) in lookup for c in lesion_coords), 'lesion_coord_missing_from_full')
    lesion_indices = {lookup[tuple(c)] for c in lesion_coords}
    selected = np.array(sorted(set(default_indices.tolist()) | lesion_indices), dtype=int)
    require(len(selected) <= 512, 'recovered_token_budget_exceeded')
    return selected, {'variant': VARIANT, 'full_tokens': len(full_coords),
        'default_tokens': len(default_coords), 'recovered_tokens': len(selected),
        'added_lesion_tokens': len(set(selected)-set(default_indices)),
        'all_candidate_footprints': len(lesion_indices), 'all_candidate_footprints_covered': True,
        'default_patch_values_bit_identical': True, 'token_budget': 512,
        'official_default_attention_context': False}


def nearest_neighbor_footprints(mask_zyx, source_affine, processed_affine, size_xyz, view, *, allow_empty=False):
    import numpy as np
    import SimpleITK as sitk
    def image_for(array, affine):
        image = sitk.GetImageFromArray(array)
        spacing = np.linalg.norm(affine[:3, :3], axis=0)
        direction = affine[:3, :3] / spacing
        require(np.allclose(direction.T @ direction, np.eye(3), atol=1e-6), 'resample_direction_not_orthonormal')
        image.SetSpacing(spacing.tolist()); image.SetDirection(direction.ravel().tolist())
        image.SetOrigin(affine[:3, 3].tolist())
        return image
    original = image_for(mask_zyx, source_affine)
    reference = image_for(np.zeros(tuple(size_xyz)[::-1], dtype=np.uint8), processed_affine)
    mapped = sitk.Resample(original, reference, sitk.Transform(3, sitk.sitkIdentity), sitk.sitkNearestNeighbor, 0, sitk.sitkUInt8)
    arr = sitk.GetArrayFromImage(mapped)
    permutation = ((0, 1, 2), (1, 0, 2), (2, 1, 0))[view]
    indices = np.argwhere(arr.transpose(permutation))
    require(allow_empty or len(indices) > 0, 'nearest_neighbor_empty_candidate')
    coords = {tuple(c) for c in indices // PATCH}
    return coords, {'method': 'SIMPLEITK_PHYSICAL_NEAREST_NEIGHBOR_IDENTITY',
                    'processed_foreground_voxels': len(indices), 'patch_footprints': len(coords),
                    'resampled_mask_sha256': array_digest(arr), 'mask_saved': False}


def validate_support_sets(centres, sampled, support, oracle_support, selected=None):
    require(bool(support), 'empty_physical_support')
    require((centres | sampled) <= support, 'centre_or_nn_outside_support')
    require(oracle_support <= support, 'independent_oracle_support_missing')
    if selected is not None:
        require(support <= selected, 'recovered_physical_support_incomplete')


def voxel_support_coverage(mask, source_affine, processed_affine, loaded, processed, view, full_coords, sampled):
    """Conservative closed AABB of native half-open voxel support; no mask dilation.

    Bounds expand by 5e-7 mm along each orthogonal target axis and one outward
    float64 ULP. Corner displacement is checked <=1e-6 mm. Contacts count on
    both sides. The finite patch universe excludes out-of-grid contact neighbours;
    raw physical support outside the crop is rejected, never clipped.
    """
    import itertools
    from collections import Counter

    import numpy as np

    require(tuple(loaded.GetSize()) == tuple(mask.shape[::-1]), 'oracle_loaded_shape_mismatch')
    require(tuple(processed.GetSize()) == tuple(np.asarray(processed.GetSize(), int)), 'oracle_processed_size_invalid')
    spacing = np.asarray(processed.GetSpacing())
    expected_view = 0 if np.unique(spacing).size == 1 else 2-int(np.argmax(spacing))
    require(view == expected_view, 'oracle_acquisition_axis_mismatch')
    source_xyz = np.argwhere(mask)[:, ::-1]
    require(len(source_xyz) > 0, 'empty_support_candidate')
    offsets = np.array(list(itertools.product((-.5, .5), repeat=3)))
    native_corners = source_xyz[:, None, :] + offsets
    mapping = np.linalg.solve(processed_affine, source_affine)
    matrix_points = np.concatenate((native_corners, np.ones((*native_corners.shape[:2], 1))), axis=2) @ mapping.T
    oracle_points = np.empty_like(matrix_points[:, :, :3])
    max_error = 0.
    for i, corners in enumerate(native_corners):
        for j, index in enumerate(corners):
            # Independently loaded/runtime image objects, not images reconstructed
            # from the matrix under test. Tests supply explicit synthetic images.
            physical = loaded.TransformContinuousIndexToPhysicalPoint(tuple(index))
            oracle_points[i, j] = processed.TransformPhysicalPointToContinuousIndex(physical)
            matrix_physical = processed.TransformContinuousIndexToPhysicalPoint(tuple(matrix_points[i, j, :3]))
            max_error = max(max_error, float(np.linalg.norm(np.asarray(physical)-matrix_physical)))
    require(max_error <= ORACLE_ERROR_MM, 'independent_corner_oracle_mismatch')
    lo, hi = matrix_points[:, :, :3].min(1), matrix_points[:, :, :3].max(1)
    oracle_lo, oracle_hi = oracle_points.min(1), oracle_points.max(1)
    size = np.asarray(processed.GetSize())
    require(bool((lo >= -.5).all() and (hi <= size-.5).all()
                 and (oracle_lo >= -.5).all() and (oracle_hi <= size-.5).all()), 'physical_support_outside_crop')
    lengths = np.linalg.norm(processed_affine[:3, :3], axis=0)
    directions = processed_affine[:3, :3] / lengths
    require(np.allclose(directions.T @ directions, np.eye(3), atol=1e-6), 'processed_support_axes_not_orthonormal')
    expanded_lo = np.nextafter(lo-OUTWARD_PAD_AXIS_MM/lengths, -np.inf)
    expanded_hi = np.nextafter(hi+OUTWARD_PAD_AXIS_MM/lengths, np.inf)
    maximum_delta = np.maximum(lo-expanded_lo, expanded_hi-hi).max(0)
    numerical_bound = max(float(np.linalg.norm(processed_affine[:3, :3] @ (maximum_delta*sign)))
                          for sign in itertools.product((-1, 1), repeat=3))
    require(numerical_bound <= NUMERICAL_BOUND_MM, 'support_outward_rounding_budget_exceeded')
    permutation = ((0, 1, 2), (1, 0, 2), (2, 1, 0))[view]
    shape = size[::-1][list(permutation)]
    require(bool((shape % PATCH == 0).all()), 'support_patch_grid_not_integral')
    patch_grid_shape = shape // PATCH
    oracle_grid = np.array(list(itertools.product(*(range(int(n)) for n in patch_grid_shape))), dtype=int)
    require({tuple(c) for c in oracle_grid} == {tuple(c) for c in full_coords}, 'complete_patch_grid_mismatch')
    # Matrix enumeration by outward bounds; oracle independently tests each
    # finite grid cell against raw eight-corner AABBs with inclusive contact.
    patch_lo, patch_hi = oracle_grid*np.array(PATCH)-.5, (oracle_grid+1)*np.array(PATCH)-.5
    support_counts, oracle_counts = Counter(), Counter()
    envelope_outside_contacts = 0
    for i in range(len(source_xyz)):
        lower = expanded_lo[i, ::-1][list(permutation)]
        upper = expanded_hi[i, ::-1][list(permutation)]
        start = np.floor((lower+.5)/PATCH).astype(int)
        end = np.floor((upper+.5)/PATCH).astype(int)
        if np.any(start < 0) or np.any(end >= patch_grid_shape):
            envelope_outside_contacts += 1
        # Intersection with the finite patch universe is explicit, not clipping
        # source geometry. Raw support was independently required inside above.
        ranges = [range(max(0, int(a)), min(int(n)-1, int(b))+1)
                  for a, b, n in zip(start, end, patch_grid_shape, strict=True)]
        support_counts.update(itertools.product(*ranges))
        olo, ohi = oracle_lo[i, ::-1][list(permutation)], oracle_hi[i, ::-1][list(permutation)]
        intersects = np.all(patch_hi >= olo, axis=1) & np.all(patch_lo <= ohi, axis=1)
        oracle_counts.update(tuple(c) for c in oracle_grid[intersects])
    support, oracle_support = set(support_counts), set(oracle_counts)
    centre_indices, _, centre_info = token_partition(mask, source_affine, processed_affine, size, view, full_coords)
    centres = {tuple(c) for c in full_coords[centre_indices]}
    direct_centres = np.c_[source_xyz, np.ones(len(source_xyz))] @ mapping.T
    centre_dhw = direct_centres[:, :3][:, ::-1][:, permutation]
    centre_counts = Counter(tuple(c) for c in np.floor((centre_dhw+.5)/PATCH).astype(int))
    centre_info['controls_used_for_forward'] = False
    centre_info.pop('control_policy', None)
    validate_support_sets(centres, sampled, support, oracle_support)
    result = {'contract': SUPPORT_CONTRACT, 'source_voxels': len(source_xyz),
              'source_corners_checked': len(source_xyz)*8, 'oracle_max_physical_error_mm': max_error,
              'oracle_error_budget_mm': ORACLE_ERROR_MM, 'outward_axis_pad_mm': OUTWARD_PAD_AXIS_MM,
              'maximum_outward_corner_displacement_mm': numerical_bound,
              'numerical_expansion_bound_mm': NUMERICAL_BOUND_MM,
              'bounds_policy': 'HALF_OPEN_NATIVE_CELLS_CLOSED_AABB_CONTACT_ON_BOTH_SIDES_OUTWARD_PAD_PLUS_ULP',
              'raw_support_clipped': False, 'numeric_envelopes_intersected_with_finite_grid': envelope_outside_contacts,
              'conservative_aabb_not_exact_intersection_volume': True,
              'centre_patch_count': len(centres), 'nn_patch_count': len(sampled), 'support_patch_count': len(support),
              'independent_oracle_aabb_patch_count': len(oracle_support),
              'conservative_extra_beyond_oracle': len(support-oracle_support),
              'conservative_extra_beyond_centres_or_nn': len(support-(centres|sampled)),
              'oracle_grid_cells_tested': len(source_xyz)*len(oracle_grid),
              'centre_and_nn_subset_of_support': True, 'oracle_support_complete': True,
              'per_patch': [{'patch_dhw': [int(x) for x in c], 'source_voxel_aabb_count': support_counts[c],
                             'oracle_voxel_aabb_count': oracle_counts[c], 'source_centres_count': centre_counts[c], 'has_centre': c in centres,
                             'has_nn_sample': c in sampled} for c in sorted(support)],
              'centre_mapping': centre_info,
              'oracle_geometry_origin': 'ACTUAL_LOADED_AND_PROCESSED_SIMPLEITK_OBJECTS'}
    return support, result



def json_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def load_reviewed_preflight(path):
    require(digest(path) == REVIEWED_PREFLIGHT_SHA, 'reviewed_preflight_sha_mismatch')
    report = json.loads(Path(path).read_text())
    require(report['case'] == 'VS-SEG-240' and report['coverage_contract'] == 'voxel-support-v2'
            and report['status'] == 'SUPPORT_V2_PREFLIGHT_PASSED'
            and not report['forward_completed'] and not report['encoder_constructed']
            and not report['head_constructed'] and not report['forward_attempt_intent_recorded'],
            'reviewed_preflight_not_eligible')
    return report


def source_geometry_bindings(candidate, source_affine, processed_affine):
    binding = candidate.source_binding
    return {'source_binding': json_digest({'source': binding.source_digest,
             'geometry': binding.geometry_digest, 'ordered_sops': binding.ordered_sop_digest}),
            'source_geometry': array_digest(source_affine), 'processed_geometry': array_digest(processed_affine)}


def verify_reviewed_input(report, actual, bindings, expected_bindings):
    # Both groups are required; no missing identity is filled from the expected side.
    require(bindings == expected_bindings and bool(bindings), 'reviewed_source_binding_changed')
    fields = ('candidate_sha256', 'mask_sha256', 'token_coordinates_sha256', 'selected_patch_values_sha256',
              'lesion_token_indices', 'control_token_indices', 'model_assets')
    require(all(field in actual and actual[field] == report[field] for field in fields), 'reviewed_input_pin_changed')
    require(actual['support_coverage']['contract'] == SUPPORT_CONTRACT, 'reviewed_contract_changed')
    for field in ('source_voxels', 'source_corners_checked', 'centre_patch_count', 'nn_patch_count', 'support_patch_count'):
        require(actual['support_coverage'][field] == report['support_coverage'][field], 'reviewed_coverage_changed')
    require(actual['recovery'] == report['recovery'] and actual['mapping'] == report['mapping'], 'reviewed_selection_changed')


def validate_feature_arrays(arrays, metadata, expected_bindings):
    import numpy as np
    require(metadata.get('schema') == 'MUI_RESEARCH_FEATURES_V1' and metadata.get('result_kind') == FEATURE_KIND
            and metadata.get('type_status') == 'unknown' and metadata.get('coverage_contract') == SUPPORT_CONTRACT
            and metadata.get('usable_for_training') is False
            and metadata.get('data_role') == 'SEALED_VS_TEST_TECHNICAL_ARTIFACT_NOT_TRAIN_OR_TUNE',
            'research_feature_identity')
    bindings = metadata.get('bindings')
    require(isinstance(bindings, dict) and set(bindings) == FEATURE_BINDINGS and bindings == expected_bindings
            and all(isinstance(v, str) and len(v) == 64 and all(c in '0123456789abcdef' for c in v)
                    for v in bindings.values()), 'research_feature_bindings')
    require(set(arrays) == {'features', 'coordinates', 'lesion_indices', 'control_indices'}, 'research_feature_members')
    f, c, lesion, control = (arrays[k] for k in ('features', 'coordinates', 'lesion_indices', 'control_indices'))
    require(f.dtype == np.float32 and f.ndim == 2 and 0 < len(f) <= 512 and f.shape[1] == 768
            and np.isfinite(f).all(), 'research_feature_values')
    require(c.dtype == np.int64 and c.shape == (len(f), 3) and (c >= 0).all()
            and len(set(map(tuple, c))) == len(c), 'research_feature_coordinates')
    require(all(a.dtype == np.int64 and a.ndim == 1 and (a >= 0).all() and (a < len(f)).all()
                for a in (lesion, control)), 'research_feature_indices')
    validate_groups(lesion.tolist(), control.tolist())
    require(metadata.get('arrays_sha256') == {k: array_digest(v) for k, v in arrays.items()}, 'research_feature_array_digest')
    require(array_digest(c) == bindings['token_coordinates'], 'research_feature_coordinate_binding')


def load_research_features(path, expected_bindings, *, expected_file_sha):
    import io
    import zipfile

    import numpy as np
    # One bounded immutable snapshot owns every subsequent identity/format check.
    # Reopening the path after hashing would admit replacement-file races.
    with Path(path).open('rb') as stream:
        snapshot = stream.read(8*1024**2+1)
    require(0 < len(snapshot) <= 8*1024**2, 'research_feature_file_size')
    require(hashlib.sha256(snapshot).hexdigest() == expected_file_sha, 'research_feature_file_sha_mismatch')
    with zipfile.ZipFile(io.BytesIO(snapshot)) as z:
        infos = z.infolist()
        expected = {'features.npy', 'coordinates.npy', 'lesion_indices.npy', 'control_indices.npy', 'metadata_json.npy'}
        require(len(infos) == 5 and {i.filename for i in infos} == expected
                and all(0 < i.file_size <= 4*1024**2 and not i.flag_bits & 1 for i in infos)
                and sum(i.file_size for i in infos) <= 8*1024**2, 'research_feature_archive_members')
    with np.load(io.BytesIO(snapshot), allow_pickle=False) as data:
        meta = data['metadata_json']
        require(meta.dtype == np.uint8 and meta.ndim == 1 and len(meta) <= 65536, 'research_feature_metadata')
        metadata = json.loads(meta.tobytes().decode('utf8'))
        arrays = {k: data[k].copy() for k in ('features', 'coordinates', 'lesion_indices', 'control_indices')}
    require(isinstance(metadata, dict), 'research_feature_metadata')
    validate_feature_arrays(arrays, metadata, expected_bindings)
    return arrays, metadata


def save_research_features(path, features, coordinates, lesion, control, bindings):
    import numpy as np
    arrays = {'features': features, 'coordinates': coordinates, 'lesion_indices': lesion, 'control_indices': control}
    metadata = {'schema': 'MUI_RESEARCH_FEATURES_V1', 'result_kind': FEATURE_KIND,
                'type_status': 'unknown', 'coverage_contract': SUPPORT_CONTRACT, 'bindings': bindings,
                'usable_for_training': False, 'data_role': 'SEALED_VS_TEST_TECHNICAL_ARTIFACT_NOT_TRAIN_OR_TUNE',
                'arrays_sha256': {k: array_digest(v) for k, v in arrays.items()}}
    validate_feature_arrays(arrays, metadata, bindings)
    require(not Path(path).exists(), 'research_feature_output_exists')
    with Path(path).open('xb') as stream:
        np.savez_compressed(stream, **arrays, metadata_json=np.frombuffer(json.dumps(metadata, sort_keys=True).encode(), dtype=np.uint8))
    file_sha = digest(path)
    restored, restored_metadata = load_research_features(path, bindings, expected_file_sha=file_sha)
    require(restored_metadata == metadata and all(restored[k].dtype == a.dtype and restored[k].shape == a.shape
            and restored[k].tobytes() == a.tobytes() for k, a in arrays.items()) and digest(path) == file_sha,
            'research_feature_roundtrip_changed')
    return {'file_sha256': file_sha, 'arrays_sha256': metadata['arrays_sha256'],
            'bindings': bindings, 'safe_roundtrip_bit_identical': True, 'result_kind': FEATURE_KIND}


def child(work, *, coverage_contract='nn-equality-v1', preflight_only=False, reviewed_preflight=None):
    for name in ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS',
                 'ITK_GLOBAL_DEFAULT_NUMBER_OF_THREADS', 'NUMEXPR_NUM_THREADS'):
        os.environ[name] = '4'
    result = {'case': CASE, 'coverage_contract': coverage_contract,
              'status': 'STOPPED_BEFORE_FORWARD', 'type_status': 'unknown',
              'forward_completed': False, 'new_kcl_forward': False, 'training': False}
    try:
        deadline = time.monotonic()+900
        while not (work/'permit').is_file():
            require(time.monotonic() < deadline, 'monitor_permit_missing')
            time.sleep(.02)
        reviewed = load_reviewed_preflight(reviewed_preflight) if reviewed_preflight else None
        if reviewed is not None:
            for name, expected in reviewed['implementation_sha256'].items():
                if name not in ('experiments/neurovfm_lesion_feature_probe.py', 'tests/test_neurovfm_lesion_feature_probe.py'):
                    require(digest(ROOT/name) == expected, 'reviewed_dependency_implementation_changed')
            require(digest(ENCODER.parent/'config.json') == 'c7a4ef6aa982611f067b36aa3a9847fe4f20798dbd6642ff58d210100bbfaef9',
                    'reviewed_normalization_config_changed')
            require(digest(WHEEL) == '714135704d54f42adc77585d54747e9d42580e03746ca90441e869ba7b3fc324', 'reviewed_wheel_changed')
        from neurovfm_static_audit import audit
        contract = audit(ENCODER, HEAD, SOURCE)
        require(contract['all_checks_passed'], 'model_asset_audit_failed')
        reader_workers = []
        series, candidate = validated_candidate(reader_workers)
        result.update(candidate_sha256=CANDIDATE_SHA, mask_sha256=array_digest(candidate.mask_zyx),
                      model_assets={'source_commit': contract['source']['commit'],
                          'encoder_sha256': contract['encoder']['sha256'], 'head_sha256': contract['diagnostic']['sha256']},
                      gate_status={'identity': 'PASS', 'loaded_corners': 'NOT_RUN', 'coverage': 'NOT_RUN',
                                   'patch_values_and_budget': 'NOT_RUN', 'control': 'NOT_RUN', 'model': 'NOT_RUN'})
        result['reader_worker_limits_requested'] = reader_workers
        from unittest.mock import patch

        import torch
        from neurovfm_cpu_encoder_probe import _build_cpu_class
        from neurovfm_real_input_technical_probe import _load_official_preprocessor

        torch.set_num_threads(4); torch.set_num_interop_threads(1)
        preprocessor_class, normalization_class = _load_official_preprocessor(SOURCE)
        io_module = sys.modules['neurovfm.data.io']
        pp_module = sys.modules['neurovfm.pipelines.preprocessor']
        raw_load, raw_preprocess, raw_prepare = io_module.load_dicom_file, io_module.preprocess_image, pp_module.prepare_for_inference
        trace = {}
        def observe_load(*args, **kwargs):
            image = raw_load(*args, **kwargs)
            require(image is not None, 'official_source_load_failed')
            require(tuple(reversed(image.GetSize())) == tuple(series.volume.shape), 'official_source_shape_mismatch')
            trace['loaded_image'] = image
            trace['loaded_error_mm'] = verify_loaded_lattice(series.affine, physical_affine(image), series.volume.shape)
            return image
        def observe_preprocess(*args, **kwargs):
            image = raw_preprocess(*args, **kwargs)
            trace['processed_image'] = image
            trace['processed_affine'] = physical_affine(image)
            trace['processed_size_xyz'] = image.GetSize()
            return image
        def observe_prepare(*args, **kwargs):
            data = raw_prepare(*args, **kwargs)
            require(data is not None, 'official_array_preparation_failed')
            trace['view'] = data[2]
            trace['array_and_foreground'] = (data[0][0], data[1])
            return data
        with patch.object(io_module, 'load_dicom_file', side_effect=observe_load), \
             patch.object(io_module, 'preprocess_image', side_effect=observe_preprocess), \
             patch.object(pp_module, 'prepare_for_inference', side_effect=observe_prepare):
            batch = preprocessor_class().load_study([DICOM], modality='mri')
        require(CASE == 'VS-SEG-240', 'previous_case_forward_not_authorized')
        import numpy as np
        from neurovfm.data.preprocess import tokenize_volume
        default_coords = batch['coords'].numpy()
        full_values, full_coords, _ = tokenize_volume(*trace['array_and_foreground'], patch_size=PATCH, remove_background=False)
        full_values = full_values.astype(np.float32)
        full_lesion, _, full_mapping = token_partition(candidate.mask_zyx, series.affine,
            trace['processed_affine'], trace['processed_size_xyz'], trace['view'], full_coords)
        full_mapping.pop('control_policy', None)
        full_mapping['controls_used_for_forward'] = False
        result['gate_status']['loaded_corners'] = 'PASS'
        support_v2 = coverage_contract == 'voxel-support-v2'
        require(not support_v2 or preflight_only or reviewed is not None, 'v2_forward_not_authorized')
        nn_footprints, nn_info = nearest_neighbor_footprints(candidate.mask_zyx, series.affine,
            trace['processed_affine'], trace['processed_size_xyz'], trace['view'], allow_empty=support_v2)
        if support_v2:
            required_coords, support_info = voxel_support_coverage(candidate.mask_zyx, series.affine,
                trace['processed_affine'], trace['loaded_image'], trace['processed_image'], trace['view'], full_coords, nn_footprints)
            required_array = np.array(sorted(required_coords), dtype=int)
            result['support_coverage'] = support_info
        else:
            require(nn_footprints == {tuple(c) for c in full_coords[full_lesion]}, 'two_spatial_footprint_methods_disagree')
            required_array = full_coords[full_lesion]
            required_coords = {tuple(c) for c in required_array}
        result['gate_status']['coverage'] = 'PASS'
        selected, recovery = recover_token_selection(full_values, full_coords, batch['img'].numpy(),
                                                    default_coords, required_array)
        result['gate_status']['patch_values_and_budget'] = 'PASS'
        coords = full_coords[selected]
        if support_v2:
            selected_set = {tuple(c) for c in coords}
            validate_support_sets({tuple(c) for c in full_coords[full_lesion]}, nn_footprints,
                                  required_coords, required_coords, selected_set)
            lesion = np.array([i for i, c in enumerate(coords) if tuple(c) in required_coords], dtype=int)
            available = sorted((i for i, c in enumerate(coords) if tuple(c) not in required_coords
                                and tuple(c) in {tuple(d) for d in default_coords}), key=lambda i: tuple(coords[i]))
            control = np.array(available[:len(lesion)], dtype=int)
            validate_groups(lesion, control)
            mapping = {'contract': SUPPORT_CONTRACT, 'lesion_tokens': len(lesion), 'control_tokens': len(control),
                       'all_required_support_tokens_covered': True, 'default_foreground_controls_only': True}
        else:
            lesion, control, mapping = token_partition(candidate.mask_zyx, series.affine,
                trace['processed_affine'], trace['processed_size_xyz'], trace['view'], coords)
            require(mapping['candidate_tokens_dropped_by_background_filter'] == 0, 'candidate_coverage_incomplete')
        result['gate_status']['control'] = 'PASS'
        require(all(tuple(coords[i]) in {tuple(c) for c in default_coords} for i in control), 'control_not_default_foreground')
        tokens = torch.from_numpy(full_values[selected]).float()
        batch['img'], batch['coords'] = tokens, torch.from_numpy(coords).long()
        batch['series_cu_seqlens'] = torch.tensor([0, len(tokens)], dtype=torch.int32)
        batch['study_cu_seqlens'] = batch['series_cu_seqlens'].clone()
        batch['series_max_len'] = len(tokens)
        result.update(variant=VARIANT, recovery=recovery, nearest_neighbor_check=nn_info,
                      original_full_mapping=full_mapping)
        with (work/'coverage-preflight.json').open('x') as f:
            json.dump({'case': CASE, 'recovery': recovery, 'nearest_neighbor': nn_info,
                       'mapping': mapping, 'forward_started': False}, f, indent=2)
        require(batch['mode'] == ['mri'] and tokens.shape == (len(coords), 1024)
                and torch.isfinite(tokens).all(), 'invalid_official_batch')
        require(batch['series_cu_seqlens'].tolist() == [0, len(tokens)], 'invalid_series_boundaries')
        if preflight_only or reviewed is not None:
            result.update(status='SUPPORT_V2_PREFLIGHT_PASSED', mapping=mapping,
                          source_to_official_loaded_max_corner_error_mm=trace['loaded_error_mm'],
                          token_coordinates_sha256=array_digest(coords), selected_patch_values_sha256=array_digest(full_values[selected]),
                          encoder_constructed=False, head_constructed=False, forward_intent_created=False,
                          lesion_token_indices=lesion.tolist(), control_token_indices=control.tolist())
            if preflight_only:
                with (work/'result.json').open('x') as f:
                    json.dump(result, f, indent=2, allow_nan=False)
                return 0
        if reviewed is not None:
            # The byte-pinned candidate already contains the source lattice and
            # source identity used to qualify this newly read series.
            with np.load(CANDIDATE, allow_pickle=False) as stored:
                candidate_meta = json.loads(stored['metadata_json'].tobytes())
            source = candidate_meta['source_binding']
            expected_bindings = {'source_binding': json_digest({'source': source['source_digest'],
                'geometry': source['geometry_digest'], 'ordered_sops': source['ordered_sop_digest']}),
                'source_geometry': array_digest(np.asarray(candidate_meta['affine_lps'], dtype=np.float64))}
            reviewed_mapping = np.asarray(reviewed['original_full_mapping']['source_to_processed_index_matrix'])
            expected_bindings['processed_geometry'] = array_digest(np.asarray(candidate_meta['affine_lps']) @ np.linalg.inv(reviewed_mapping))
            actual_bindings = source_geometry_bindings(candidate, series.affine, trace['processed_affine'])
            # Geometry inversion need not be byte stable: test physical affine
            # agreement first, then bind the actual matrix bytes for the artifact.
            require(np.allclose(np.asarray(candidate_meta['affine_lps']) @ np.linalg.inv(reviewed_mapping),
                                trace['processed_affine'], rtol=0, atol=1e-10), 'reviewed_processed_geometry_changed')
            expected_bindings['processed_geometry'] = actual_bindings['processed_geometry']
            verify_reviewed_input(reviewed, result, actual_bindings, expected_bindings)
            result.update(status='READY_FOR_REVIEWED_FORWARD', reviewed_input_pins_matched=True,
                          reviewed_preflight_sha256=REVIEWED_PREFLIGHT_SHA)
        config = json.loads((ENCODER.parent/'config.json').read_text())
        normalize = normalization_class(custom_stats_list=config.get('normalization_stats'))
        normalized = normalize.normalize(tokens.clone(), batch['mode'], batch['path'],
                                        cu_seqlens=batch['series_cu_seqlens'], sizes=batch['size'])
        require(torch.isfinite(normalized).all(), 'nonfinite_normalized_tokens')
        encoder = _build_cpu_class(SOURCE, WHEEL)(**config['params']).eval()
        result['encoder_constructed'] = True
        encoder.load_state_dict(torch.load(ENCODER, map_location='cpu', weights_only=True, mmap=True), strict=True)
        (work/'forward-intent.json').write_text('{"attempt":1}\n')
        result['forward_attempted'] = True
        started = time.monotonic()
        with torch.inference_mode(), torch.autocast('cpu', dtype=torch.bfloat16):
            features = encoder(normalized, batch['coords'], cu_seqlens=batch['series_cu_seqlens'],
                               max_seqlen=batch['series_max_len'], use_flash_attn=False)
        result.update(forward_completed=True, forward_intent_created=True, gate_status=dict(result['gate_status'], model='RETURNED_UNVALIDATED'))
        require(features.shape == (len(coords), 768) and torch.isfinite(features).all(), 'invalid_encoder_features')
        result['gate_status']['model'] = 'PASS'
        a, b = features[lesion].float().mean(0), features[control].float().mean(0)
        require(a.norm() > 0 and b.norm() > 0, 'zero_pooled_embedding')
        cosine = float(torch.nn.functional.cosine_similarity(a, b, dim=0))
        l2 = float(torch.linalg.vector_norm(a-b))
        if reviewed is not None:
            feature_bindings = dict(actual_bindings, reviewed_preflight=REVIEWED_PREFLIGHT_SHA,
                candidate=CANDIDATE_SHA, mask=array_digest(candidate.mask_zyx),
                encoder=contract['encoder']['sha256'], official_source=json_digest(contract['source']),
                normalization_config=digest(ENCODER.parent/'config.json'), implementation=digest(__file__),
                token_coordinates=array_digest(coords), selected_patch_values=array_digest(full_values[selected]))
            feature_receipt = save_research_features(work/'research-features.npz', features.float().numpy(),
                coords.astype(np.int64), lesion.astype(np.int64), control.astype(np.int64), feature_bindings)
            result['research_features'] = feature_receipt
        result.update(status='TECHNICAL_FEATURE_PROBE_COMPLETED', forward_completed=True,
            forward_seconds=time.monotonic()-started,
            model={'source_commit': contract['source']['commit'], 'encoder_sha256': contract['encoder']['sha256'],
                   'mri_head_sha256_verified_not_run': contract['diagnostic']['sha256'], 'threads': torch.get_num_threads(),
                   'interop_threads': torch.get_num_interop_threads(),
                   'cpu_operator_equivalence_to_official_gpu': 'UNPROVEN'},
            candidate_sha256=CANDIDATE_SHA, mask_sha256=array_digest(candidate.mask_zyx),
            source_geometry_sha256=array_digest(series.affine), processed_geometry_sha256=array_digest(trace['processed_affine']),
            source_to_official_loaded_max_corner_error_mm=trace['loaded_error_mm'],
            mapping=mapping, token_coordinates_sha256=array_digest(coords),
            lesion_token_indices=lesion.tolist(), control_token_indices=control.tolist(),
            embeddings={'shape': list(features.shape), 'finite': True,
                        'all_features_sha256': array_digest(features.float().numpy()),
                        'lesion_mean_sha256': array_digest(a.numpy()), 'control_mean_sha256': array_digest(b.numpy())},
            predefined_metrics={'cosine_between_pooled_means': cosine, 'euclidean_between_pooled_means': l2},
            limitations=['Single technical development case, not classification validation',
                         'Features have whole-series self-attention context',
                         'Control tokens are not clinically adjudicated normal tissue',
                         'Patch pooling is irreversible; no voxelwise classification',
                         'No trained or calibrated lesion-type head; type remains unknown'])
    except Exception as exc:
        result.update(status='STOP_AFTER_FORWARD' if result['forward_completed'] else 'STOPPED_BEFORE_FORWARD',
                      error_type=type(exc).__name__)
        if isinstance(exc, ProbeRejected):
            result['failure_code'] = str(exc)
    with (work/'result.json').open('x') as f:
        json.dump(result, f, indent=2, allow_nan=False)
    return 0


def parent(output, *, coverage_contract='nn-equality-v1', preflight_only=False, reviewed_preflight=None):
    require(not output.exists() and not output.is_symlink(), 'output_exists')
    require(not output.parent.exists(), 'output_run_directory_exists')
    output.parent.mkdir()
    from remind_mr_input_preflight import supervise
    work = Path(tempfile.mkdtemp(prefix='worker-', dir=output.parent))
    command = [sys.executable, str(Path(__file__).resolve()), '--case', CASE,
               '--recover-lesion-tokens', '--coverage-contract', coverage_contract, '--child-work', str(work)]
    if preflight_only:
        command.append('--preflight-only')
    if reviewed_preflight is not None:
        command.extend(['--execute-reviewed-preflight', str(reviewed_preflight.resolve())])
    resources = supervise(command, work, timeout=900, rss_limit=12*1024**3)
    result = {'case': CASE, 'type_status': 'unknown', 'status': resources['status'],
              'forward_completed': False, 'resources': resources,
              'forward_attempt_intent_recorded': (work/'forward-intent.json').exists()}
    if resources['status'] == 'COMPLETED' and (work/'result.json').is_file():
        result.update(json.loads((work/'result.json').read_text()))
    if reviewed_preflight is not None and result['status'] == 'TECHNICAL_FEATURE_PROBE_COMPLETED' and not (
            result.get('research_features') and (work/'research-features.npz').is_file()):
        result.update(status='STOP_FEATURE_PERSISTENCE', feature_artifact_qualified=False)
    if result.get('research_features') and (work/'research-features.npz').is_file():
        receipt = result['research_features']
        try:
            require(digest(work/'research-features.npz') == receipt['file_sha256'], 'feature_copy_source_changed')
            with (output.parent/'research-features.npz').open('xb') as dest:
                dest.write((work/'research-features.npz').read_bytes())
            load_research_features(output.parent/'research-features.npz', receipt['bindings'], expected_file_sha=receipt['file_sha256'])
            receipt['persisted_and_reread'] = True
        except Exception:
            result.update(status='STOP_FEATURE_PERSISTENCE', feature_artifact_qualified=False)
    if (work/'coverage-preflight.json').is_file():
        with (output.parent/'coverage-preflight.json').open('xb') as dest:
            dest.write((work/'coverage-preflight.json').read_bytes())
    if (work/'child.log').is_file():
        with (output.parent/'child.log').open('xb') as dest:
            dest.write((work/'child.log').read_bytes())
    if resources['cleanup_confirmed']:
        try:
            shutil.rmtree(work)
            result['temporary_files_removed'] = True
        except OSError:
            result.update(status='STOP_CLEANUP', temporary_files_removed=False)
    result['implementation_sha256'] = {name: digest(ROOT/name) for name in (
        'experiments/neurovfm_lesion_feature_probe.py', 'tests/test_neurovfm_lesion_feature_probe.py',
        'experiments/neurovfm_cpu_encoder_probe.py', 'experiments/neurovfm_real_input_technical_probe.py',
        'experiments/neurovfm_static_audit.py', 'experiments/remind_mr_input_preflight.py')}
    with output.open('x') as f:
        json.dump(result, f, indent=2, allow_nan=False)
    print(json.dumps({k: result[k] for k in ('case', 'status', 'type_status', 'forward_completed')}))
    success = result['forward_completed'] and result['status'] == 'TECHNICAL_FEATURE_PROBE_COMPLETED'
    success |= preflight_only and result['status'] == 'SUPPORT_V2_PREFLIGHT_PASSED'
    return 0 if success else 1


def reader_preflight(output):
    """Two source reads, byte-level comparison; no model or feature recomputation."""
    from unittest.mock import patch

    import numpy as np

    import study_data
    from tumor_model_admission import default_vs_t1_candidate_identity_provider

    require(not output.exists() and not output.is_symlink(), 'output_exists')
    require(not output.parent.exists(), 'output_run_directory_exists')
    previous_path = ROOT/'Annotation_Projects/neurovfm-lesion-203-20261101/report.json'
    previous_sha = '1ff661f2621f9a250afab433822622956e401799feb1b6b6fb5273028725e9db'
    require(digest(previous_path) == previous_sha, 'previous_run_receipt_mismatch')
    previous = json.loads(previous_path.read_text())
    original_pool = study_data.ThreadPoolExecutor
    baseline_workers, limited_workers = [], []
    def observed_pool(*args, **kwargs):
        baseline_workers.append(kwargs['max_workers'])
        return original_pool(*args, **kwargs)
    with patch.object(study_data, 'ThreadPoolExecutor', side_effect=observed_pool):
        baseline = study_data.read_series_directory(str(DICOM)).series
    require(len(baseline) == 1, 'baseline_source_count')
    baseline = baseline[0]
    series, candidate = validated_candidate(limited_workers)
    require(max(limited_workers) <= 4, 'reader_worker_limit_not_proven')
    require(series.volume.dtype == baseline.volume.dtype and np.array_equal(series.volume, baseline.volume), 'reader_pixels_changed')
    require(np.array_equal(series.affine, baseline.affine), 'reader_affine_changed')
    require(len(series.datasets) == len(baseline.datasets)
            and all(a == b for a, b in zip(series.datasets, baseline.datasets, strict=True)), 'reader_datasets_changed')
    require(series.source_binding == baseline.source_binding
            and series.geometry_binding == baseline.geometry_binding, 'reader_binding_changed')
    identity = default_vs_t1_candidate_identity_provider(baseline)
    require(identity is not None and identity[1].source_binding == candidate.source_binding, 'baseline_candidate_binding_changed')
    require(array_digest(candidate.mask_zyx) == previous['mask_sha256'], 'previous_candidate_mask_changed')
    require(array_digest(series.affine) == previous['source_geometry_sha256'], 'previous_source_geometry_changed')
    binding_digest = hashlib.sha256(json.dumps(candidate.source_binding_dict, sort_keys=True).encode()).hexdigest()
    report = {'case': CASE, 'status': 'READER_EQUIVALENCE_ONLY', 'type_status': 'unknown',
              'baseline_reader_workers_created': baseline_workers, 'limited_reader_workers_created': limited_workers,
              'source_frames': len(series.datasets), 'source_shape_zyx': list(series.volume.shape),
              'source_array_sha256': array_digest(series.volume), 'source_affine_sha256': array_digest(series.affine),
              'candidate_sha256': digest(CANDIDATE), 'mask_sha256': array_digest(candidate.mask_zyx),
              'source_binding_sha256': binding_digest,
              'source_pixels_affine_headers_order_and_binding_equal': True,
              'previous_run_sha256': previous_sha, 'previous_run_thread_contract_passed': False,
              'new_forward_intent': False, 'model_forward_executed': False,
              'torch_loaded_in_this_process': 'torch' in sys.modules,
              'controlled_pool_limit': 4, 'whole_process_os_thread_peak': 'UNMEASURED',
              'model_thread_configuration_not_executed': {'torch_compute': 4, 'torch_interop': 1,
                  'BLAS_ITK_environment_target': 4},
              'implementation_sha256': {name: digest(ROOT/name) for name in (
                  'experiments/neurovfm_lesion_feature_probe.py', 'tests/test_neurovfm_lesion_feature_probe.py', 'study_data.py')}}
    output.parent.mkdir()
    with output.open('x') as f:
        json.dump(report, f, indent=2)
    print(json.dumps({k: report[k] for k in ('status', 'baseline_reader_workers_created',
          'limited_reader_workers_created', 'source_frames', 'model_forward_executed')}))
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--case', choices=['VS-SEG-203', 'VS-SEG-240'], default='VS-SEG-203')
    p.add_argument('--recover-lesion-tokens', action='store_true')
    p.add_argument('--coverage-contract', choices=['nn-equality-v1', 'voxel-support-v2'], default='nn-equality-v1')
    p.add_argument('--preflight-only', action='store_true')
    p.add_argument('--execute-reviewed-preflight', type=Path)
    p.add_argument('--output', type=Path)
    p.add_argument('--reader-preflight-only', action='store_true')
    p.add_argument('--child-work', type=Path, help=argparse.SUPPRESS)
    args = p.parse_args()
    activate_case(args.case)
    if args.child_work:
        require(args.case == 'VS-SEG-240' and args.recover_lesion_tokens, 'forward_case_or_variant_not_authorized')
        require(args.coverage_contract == 'voxel-support-v2' and (args.preflight_only != bool(args.execute_reviewed_preflight)), 'new_forward_not_authorized')
        return child(args.child_work, coverage_contract=args.coverage_contract, preflight_only=args.preflight_only,
                     reviewed_preflight=args.execute_reviewed_preflight)
    require(args.output is not None, 'output_required')
    if args.reader_preflight_only:
        require(args.case == 'VS-SEG-203' and not args.recover_lesion_tokens, 'reader_case_not_authorized')
        return reader_preflight(args.output)
    require(args.case == 'VS-SEG-240' and args.recover_lesion_tokens, 'forward_case_or_variant_not_authorized')
    require(args.coverage_contract == 'voxel-support-v2' and (args.preflight_only != bool(args.execute_reviewed_preflight)), 'new_forward_not_authorized')
    if args.execute_reviewed_preflight:
        load_reviewed_preflight(args.execute_reviewed_preflight)  # refuse before launching/creating an output
    return parent(args.output, coverage_contract=args.coverage_contract, preflight_only=args.preflight_only,
                  reviewed_preflight=args.execute_reviewed_preflight)


if __name__ == '__main__':
    raise SystemExit(main())
