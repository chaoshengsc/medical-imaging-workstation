"""Pure DICOM patient-space geometry checks used by the product load path.

The workstation stores classic single-frame slices as a NumPy ``(slice, row,
column)`` array.  That array is only an anatomical axial volume when the DICOM
orientation and positions prove it; array shape alone is not evidence.
"""

import hashlib
import json
from dataclasses import dataclass

import numpy as np

DIRECTION_NORM_ATOL = 1e-4
ORTHOGONALITY_ATOL = 1e-6
ORIENTATION_CONSISTENCY_ATOL = 1e-4
CANONICAL_ORIENTATION_ATOL = 1e-4
SPACING_RTOL = 1e-3
SPACING_ATOL_MM = 1e-4
POSITION_ATOL_MM = 1e-3
BOUNDED_MR_GRID_SCHEMA = "fixed-normal-ls-v1"
CANONICAL_AXIAL_IOP = np.array((1.0, 0.0, 0.0, 0.0, 1.0, 0.0))


@dataclass(frozen=True)
class SeriesGeometry:
    """Independently usable capabilities derived from one DICOM series."""

    hu_calibrated: bool
    canonical_orientation: bool
    inplane_spacing_valid: bool
    uniform_z_geometry_valid: bool
    sort_indices: tuple[int, ...] | None
    projected_positions_mm: tuple[float, ...] | None
    slice_spacing_mm: float | None


def _finite_vector(dataset, name, length):
    try:
        value = np.asarray(getattr(dataset, name), dtype=float)
    except (AttributeError, TypeError, ValueError):
        return None
    if value.shape != (length,) or not np.all(np.isfinite(value)):
        return None
    return value


def _finite_scalar(dataset, name):
    try:
        value = float(getattr(dataset, name))
    except (AttributeError, TypeError, ValueError):
        return None
    return value if np.isfinite(value) else None


def _normalized_terms(dataset, name):
    """Return upper-case DICOM text values without depending on pydicom types."""
    try:
        raw = getattr(dataset, name)
    except AttributeError:
        return ()
    if raw is None:
        return ()
    if isinstance(raw, str):
        values = raw.split("\\")
    else:
        try:
            values = list(raw)
        except TypeError:
            values = [raw]
    return tuple(term for term in (str(value).strip().upper() for value in values) if term)


def _slice_has_standard_hu(dataset):
    """Prove that one supported classic CT slice maps stored values to standard HU.

    DICOM PS3.3 C.8.2 permits an omitted Rescale Type to imply HU only for an
    ORIGINAL, non-LOCALIZER, non-multi-energy CT image.  An explicit HU type is
    also accepted.  This workstation does not implement the multi-energy
    contract, so any value other than absent/NO fails closed even though some
    multi-energy images can themselves represent HU.
    """
    slope = _finite_scalar(dataset, "RescaleSlope")
    intercept = _finite_scalar(dataset, "RescaleIntercept")
    if slope is None or slope == 0 or intercept is None:
        return False

    multi_energy = _normalized_terms(dataset, "MultienergyCTAcquisition")
    if multi_energy not in ((), ("NO",)):
        return False

    rescale_type = _normalized_terms(dataset, "RescaleType")
    if rescale_type:
        return rescale_type == ("HU",)

    image_type = _normalized_terms(dataset, "ImageType")
    return bool(
        len(image_type) >= 3
        and image_type[0] == "ORIGINAL"
        and image_type[2] != "LOCALIZER"
        and "LOCALIZER" not in image_type
    )


def ct_preview_rescale(datasets):
    """缺单位的 classic CT 可预览窗位，但此结果绝不是 HU 证明。

    仅接受全卷一致的正向线性变换；这样三平面与 max/min/mean 厚层显示
    可在取片后变换，无需复制整卷。明确非 HU、LOCALIZER、多能量、混合
    变换或另有 LUT 的序列不套用 CT 预设，仍走原始灰度显示。
    """
    if not datasets:
        return None
    scale = None
    missing_units = False
    for ds in datasets:
        if (_normalized_terms(ds, 'Modality') != ('CT',)
                or str(getattr(ds, 'SOPClassUID', '')) != '1.2.840.10008.5.1.4.1.1.2'
                or _normalized_terms(ds, 'MultienergyCTAcquisition') not in ((), ('NO',))
                or hasattr(ds, 'ModalityLUTSequence')):
            return None
        image_type = _normalized_terms(ds, 'ImageType')
        unit = _normalized_terms(ds, 'RescaleType')
        if (len(image_type) < 3 or image_type[0] not in ('ORIGINAL', 'DERIVED')
                or 'LOCALIZER' in image_type or unit not in ((), ('HU',))):
            return None
        slope = _finite_scalar(ds, 'RescaleSlope')
        intercept = _finite_scalar(ds, 'RescaleIntercept')
        if slope is None or slope <= 0 or intercept is None:
            return None
        pair = (slope, intercept)
        if scale is not None and pair != scale:
            return None
        scale = pair
        missing_units |= not unit
    return scale if missing_units else None


def _is_orthonormal_iop(iop):
    """Validate one slice's two DICOM direction cosines with explicit tolerances."""
    row, column = iop[:3], iop[3:]
    normal = np.cross(row, column)
    return bool(
        np.isclose(np.linalg.norm(row), 1.0, rtol=0.0, atol=DIRECTION_NORM_ATOL)
        and np.isclose(np.linalg.norm(column), 1.0,
                       rtol=0.0, atol=DIRECTION_NORM_ATOL)
        and np.isclose(float(np.dot(row, column)), 0.0,
                       rtol=0.0, atol=ORTHOGONALITY_ATOL)
        and np.isclose(np.linalg.norm(normal), 1.0,
                       rtol=0.0, atol=DIRECTION_NORM_ATOL)
    )


def patient_coordinate(ipp, iop, pixel_spacing, row, column):
    """Map array ``(row, column)`` to DICOM patient LPS millimetres."""
    ipp = np.asarray(ipp, dtype=float)
    iop = np.asarray(iop, dtype=float)
    spacing = np.asarray(pixel_spacing, dtype=float)
    if ipp.shape != (3,) or iop.shape != (6,) or spacing.shape != (2,):
        raise ValueError("IPP/IOP/PixelSpacing must have lengths 3/6/2")
    if not np.all(np.isfinite(np.concatenate((ipp, iop, spacing)))) or np.any(spacing <= 0):
        raise ValueError("DICOM geometry values must be finite and spacing must be positive")
    return ipp + float(column) * spacing[1] * iop[:3] + float(row) * spacing[0] * iop[3:]


def _lps_direction_label(vector):
    axis = int(np.argmax(np.abs(vector)))
    value = float(vector[axis])
    return (("L", "R"), ("P", "A"), ("S", "I"))[axis][value < 0]


def voxel_plane_edge_labels(iop):
    """Derive displayed source-plane edges from IOP in patient LPS."""
    iop = np.asarray(iop, dtype=float)
    if iop.shape != (6,) or not np.all(np.isfinite(iop)):
        raise ValueError("IOP must contain six finite values")
    right = _lps_direction_label(iop[:3])
    bottom = _lps_direction_label(iop[3:])
    opposite = {"L": "R", "R": "L", "P": "A", "A": "P", "S": "I", "I": "S"}
    return {"top": opposite[bottom], "bottom": bottom,
            "left": opposite[right], "right": right}


def _normalized_floats(values):
    return [format(float(value), ".12g") for value in values]


def series_fingerprint(datasets, volume_shape):
    """Bind persisted slice-indexed data to deterministic geometry and order.

    An empty string means the current datasets cannot provide enough stable
    identity/geometry fields for safe automatic restoration.
    """
    if not datasets or len(volume_shape) != 3 or int(volume_shape[0]) != len(datasets):
        return ""
    slices = []
    seen_sops = set()
    for ds in datasets:
        sop = str(getattr(ds, "SOPInstanceUID", "") or "")
        iop = _finite_vector(ds, "ImageOrientationPatient", 6)
        ipp = _finite_vector(ds, "ImagePositionPatient", 3)
        pixel_spacing = _finite_vector(ds, "PixelSpacing", 2)
        if not sop or sop in seen_sops or iop is None or ipp is None or pixel_spacing is None:
            return ""
        seen_sops.add(sop)
        normal = np.cross(iop[:3], iop[3:])
        projected = float(np.dot(ipp, normal))
        if not np.isfinite(projected):
            return ""
        slices.append({
            "sop_instance_uid": sop,
            "iop": _normalized_floats(iop),
            "ipp": _normalized_floats(ipp),
            "projected_position_mm": format(projected, ".12g"),
            "pixel_spacing_mm": _normalized_floats(pixel_spacing),
        })
    payload = {
        "schema": "dicom-geometry-order-v1",
        "series_instance_uid": str(getattr(datasets[0], "SeriesInstanceUID", "") or ""),
        "volume_shape": [int(v) for v in volume_shape],
        "ordered_slices": slices,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def analyze_series(datasets, *, frame_shape=None) -> SeriesGeometry:
    """Return the patient-space capabilities proven by ``datasets``.

    Sorting uses ``dot(ImagePositionPatient, slice_normal)`` rather than the
    third patient coordinate, so a valid sagittal/coronal stack remains ordered
    correctly without being misrepresented as canonical axial.

    ``frame_shape`` is the decoded (rows, columns) matrix.  When supplied,
    patient-space readiness also requires every source-frame corner to fit the
    single affine used by the product, not just the slice origins.
    """
    if not datasets:
        return SeriesGeometry(False, False, False, False, None, None, None)

    # Series 不允许混合单位：每一张 decode 后保留的 slice 都必须独立证明为标准 HU。
    hu_calibrated = all(_slice_has_standard_hu(ds) for ds in datasets)

    pixel_spacings = [_finite_vector(ds, "PixelSpacing", 2) for ds in datasets]
    inplane_spacing_valid = all(
        spacing is not None and np.all(spacing > 0) for spacing in pixel_spacings
    )
    if inplane_spacing_valid:
        ref_spacing = pixel_spacings[0]
        inplane_spacing_valid = all(
            np.allclose(spacing, ref_spacing, rtol=SPACING_RTOL, atol=SPACING_ATOL_MM)
            for spacing in pixel_spacings[1:]
        )

    orientations = [_finite_vector(ds, "ImageOrientationPatient", 6) for ds in datasets]
    # 每片先独立证明 direction cosines 有限、单位长度且正交，再检查整列方向一致。
    # 只验证首片会放过“首片合法、后片轻微非正交”的畸形 series。
    orientation_valid = all(
        iop is not None and _is_orthonormal_iop(iop) for iop in orientations
    )
    normal = None
    if orientation_valid:
        ref_iop = orientations[0]
        row, column = ref_iop[:3], ref_iop[3:]
        normal = np.cross(row, column)
        orientation_valid = all(
            np.allclose(iop, ref_iop, rtol=0.0, atol=ORIENTATION_CONSISTENCY_ATOL)
            for iop in orientations[1:]
        )

    canonical_orientation = bool(
        orientation_valid
        and np.allclose(orientations[0], CANONICAL_AXIAL_IOP,
                        rtol=0.0, atol=CANONICAL_ORIENTATION_ATOL)
    )

    positions = [_finite_vector(ds, "ImagePositionPatient", 3) for ds in datasets]
    positions_valid = orientation_valid and all(position is not None for position in positions)
    projected = None
    order = None
    spacing = None
    uniform_z_geometry_valid = False
    if positions_valid:
        projected_array = np.array([float(np.dot(position, normal)) for position in positions])
        order_array = np.argsort(projected_array, kind="stable")
        sorted_positions = projected_array[order_array]
        projected = tuple(float(v) for v in sorted_positions)
        order = tuple(int(v) for v in order_array)
        if len(sorted_positions) >= 2:
            gaps = np.diff(sorted_positions)
            if np.all(gaps > SPACING_ATOL_MM):
                spacing = float(np.median(gaps))
                sorted_origins = np.asarray(positions)[order_array]
                deltas = np.diff(sorted_origins, axis=0)
                inplane_residual = deltas - gaps[:, None] * normal[None, :]
                # A small error at every adjacent slice can accumulate across
                # the stack.  The single affine built by _source_affine uses
                # the first origin and one spacing, so check every origin
                # against that same grid before enabling patient-space tools.
                expected_origins = (sorted_origins[0] +
                                    np.arange(len(sorted_origins))[:, None] *
                                    spacing * normal[None, :])
                full_stack_residual = np.linalg.norm(
                    sorted_origins - expected_origins, axis=1)
                uniform_z_geometry_valid = bool(
                    np.allclose(gaps, spacing, rtol=SPACING_RTOL, atol=SPACING_ATOL_MM)
                    and np.all(np.linalg.norm(inplane_residual, axis=1) <= POSITION_ATOL_MM)
                    and np.all(full_stack_residual <= POSITION_ATOL_MM)
                )
                if (uniform_z_geometry_valid and inplane_spacing_valid
                        and frame_shape is not None):
                    rows, columns = frame_shape
                    if rows < 1 or columns < 1:
                        uniform_z_geometry_valid = False
                    else:
                        first = int(order_array[0])
                        corners = ((0, 0), (0, columns - 1),
                                   (rows - 1, 0), (rows - 1, columns - 1))
                        for index, source_index in enumerate(order_array):
                            iop = orientations[source_index]
                            pixel_spacing = pixel_spacings[source_index]
                            origin = positions[source_index]
                            expected_origin = expected_origins[index]
                            for row_index, column_index in corners:
                                with np.errstate(over='ignore', invalid='ignore'):
                                    actual = (origin + column_index * iop[:3] * pixel_spacing[1]
                                              + row_index * iop[3:] * pixel_spacing[0])
                                    expected = (expected_origin
                                                + column_index * orientations[first][:3]
                                                * pixel_spacings[first][1]
                                                + row_index * orientations[first][3:]
                                                * pixel_spacings[first][0])
                                    error = np.linalg.norm(actual - expected)
                                if (not np.all(np.isfinite(actual))
                                        or not np.all(np.isfinite(expected))
                                        or not np.isfinite(error)
                                        or error > POSITION_ATOL_MM):
                                    uniform_z_geometry_valid = False
                                    break
                            if not uniform_z_geometry_valid:
                                break

    return SeriesGeometry(
        hu_calibrated=hu_calibrated,
        canonical_orientation=canonical_orientation,
        inplane_spacing_valid=inplane_spacing_valid,
        uniform_z_geometry_valid=uniform_z_geometry_valid,
        sort_indices=order,
        projected_positions_mm=projected,
        slice_spacing_mm=spacing,
    )


def bounded_mr_grid_fit(datasets, shape_zyx, *, legacy_affine=None):
    """Fit an explicitly opted-in MR research grid with a fixed slice normal.

    The fit can adjust only the scalar slice spacing and a constant origin.
    It cannot absorb in-plane drift into an oblique slice-step vector. Every
    source IPP and all four outer pixel-center corners are checked against the
    fitted grid using the existing product position-error budget. The source
    DICOM coordinates are never rewritten.

    Returns ``(affine_lps, proof)``. ``proof`` is ``None`` only when the
    existing affine exactly represents the source grid within floating-point
    arithmetic noise; all other accepted approximations carry a reproducible
    proof. Invalid or under-specified stacks raise ``ValueError``.
    """
    if (not datasets or not isinstance(shape_zyx, (tuple, list))
            or len(shape_zyx) != 3
            or any(isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, np.integer))
                   for value in shape_zyx)):
        raise ValueError("bounded MR grid requires a nonempty 3-D source shape")
    count, rows, columns = (int(value) for value in shape_zyx)
    if min(count, rows, columns) <= 0 or count != len(datasets) or count < 2:
        raise ValueError("bounded MR grid requires at least two complete slices")
    if any(str(getattr(ds, "Modality", "")).upper() != "MR" for ds in datasets):
        raise ValueError("bounded grid fitting is restricted to MR")

    studies = {str(getattr(ds, "StudyInstanceUID", "") or "") for ds in datasets}
    series = {str(getattr(ds, "SeriesInstanceUID", "") or "") for ds in datasets}
    sops = [str(getattr(ds, "SOPInstanceUID", "") or "") for ds in datasets]
    if (len(studies) != 1 or not next(iter(studies)) or len(series) != 1 or not next(iter(series))
            or not all(sops) or len(set(sops)) != count):
        raise ValueError("bounded MR grid requires one complete, unique source series")

    analysis = analyze_series(datasets)
    if (analysis.sort_indices != tuple(range(count)) or not analysis.inplane_spacing_valid
            or analysis.projected_positions_mm is None):
        raise ValueError("bounded MR grid requires sorted, consistent orientations and pixel spacing")
    if any((int(getattr(ds, "Rows", 0)), int(getattr(ds, "Columns", 0))) != (rows, columns)
           for ds in datasets):
        raise ValueError("bounded MR grid requires one consistent image matrix")

    orientations = [_finite_vector(ds, "ImageOrientationPatient", 6) for ds in datasets]
    positions = [_finite_vector(ds, "ImagePositionPatient", 3) for ds in datasets]
    pixel_spacings = [_finite_vector(ds, "PixelSpacing", 2) for ds in datasets]
    if any(value is None for value in (*orientations, *positions, *pixel_spacings)):
        raise ValueError("bounded MR grid requires finite source orientation and positions")
    if not all(_is_orthonormal_iop(value) for value in orientations):
        raise ValueError("bounded MR grid requires orthonormal direction cosines")

    reference_iop = orientations[0]
    reference_spacing = pixel_spacings[0]
    if any(not np.array_equal(value, reference_iop) for value in orientations[1:]):
        raise ValueError("bounded MR grid rejects per-slice orientation changes")
    if any(not np.allclose(value, reference_spacing, rtol=SPACING_RTOL, atol=SPACING_ATOL_MM)
           for value in pixel_spacings[1:]):
        raise ValueError("bounded MR grid rejects per-slice pixel-spacing changes")

    raw_normal = np.cross(reference_iop[:3], reference_iop[3:])
    normal_length = float(np.linalg.norm(raw_normal))
    if not np.isfinite(normal_length) or normal_length <= 0:
        raise ValueError("bounded MR grid has no valid fixed slice normal")
    normal = raw_normal / normal_length
    positions_array = np.asarray(positions, dtype=float)
    projected = positions_array @ normal
    gaps = np.diff(projected)
    if not np.all(gaps > SPACING_ATOL_MM):
        raise ValueError("bounded MR grid rejects duplicate or reversed slice positions")
    observed_spacing = float(np.median(gaps))
    if not np.allclose(gaps, observed_spacing, rtol=SPACING_RTOL, atol=SPACING_ATOL_MM):
        raise ValueError("bounded MR grid rejects irregular or missing slice intervals")

    # SpacingBetweenSlices is center-to-center evidence when present. SliceThickness
    # is deliberately not substituted for it because thickness need not equal pitch.
    has_spacing = [hasattr(ds, "SpacingBetweenSlices") for ds in datasets]
    if any(has_spacing) and not all(has_spacing):
        raise ValueError("bounded MR grid rejects partial SpacingBetweenSlices metadata")
    if all(has_spacing):
        try:
            declared = np.asarray([abs(float(ds.SpacingBetweenSlices)) for ds in datasets])
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError("bounded MR grid has invalid SpacingBetweenSlices metadata") from error
        if (not np.isfinite(declared).all() or np.any(declared <= SPACING_ATOL_MM)
                or not np.allclose(declared, observed_spacing, rtol=SPACING_RTOL, atol=SPACING_ATOL_MM)):
            raise ValueError("bounded MR grid spacing disagrees with declared slice spacing")

    # Exact grids retain the legacy affine, including two-slice research inputs.
    # An approximate two-slice stack cannot independently establish a stable
    # full-volume pitch and is therefore rejected rather than fitted.
    same_plane_terms = (all(np.array_equal(value, reference_iop) for value in orientations[1:])
                        and all(np.array_equal(value, reference_spacing) for value in pixel_spacings[1:]))
    if legacy_affine is not None and same_plane_terms:
        legacy_affine = np.asarray(legacy_affine, dtype=float)
        if legacy_affine.shape == (4, 4) and np.isfinite(legacy_affine).all():
            legacy_origins = np.asarray([
                legacy_affine[:3, 3] + legacy_affine[:3, 2] * z for z in range(count)
            ])
            if np.all(np.linalg.norm(positions_array - legacy_origins, axis=1) <= 1e-10):
                return legacy_affine, None
    if count < 3:
        raise ValueError("bounded MR approximation requires at least three complete slices")

    # Regress only the scalar coordinate along the fixed normal. The orthogonal
    # source-origin component is one shared intercept, never a per-slice vector.
    indices = np.arange(count, dtype=float)
    centered_indices = indices - float(indices.mean())
    if float(np.dot(centered_indices, centered_indices)) <= 0:
        raise ValueError("bounded MR grid cannot fit a slice interval")
    projected_mean = float(projected.mean())
    slice_spacing = float(np.dot(centered_indices, projected - projected_mean)
                          / np.dot(centered_indices, centered_indices))
    if not np.isfinite(slice_spacing) or slice_spacing <= SPACING_ATOL_MM:
        raise ValueError("bounded MR grid fit has invalid slice spacing")
    projected_origin = projected_mean - slice_spacing * float(indices.mean())
    inplane_origin = (positions_array - projected[:, None] * normal[None, :]).mean(axis=0)
    origin = inplane_origin + projected_origin * normal

    affine = np.eye(4, dtype=float)
    affine[:3, 0] = reference_iop[:3] * reference_spacing[1]
    affine[:3, 1] = reference_iop[3:] * reference_spacing[0]
    affine[:3, 2] = normal * slice_spacing
    affine[:3, 3] = origin

    max_origin_error = 0.0
    max_corner_error = 0.0
    worst_error = 0.0
    worst_sop = ""
    corner_indices = ((0, 0), (0, columns - 1), (rows - 1, 0), (rows - 1, columns - 1))
    for z, (ipp, iop, spacing) in enumerate(zip(positions, orientations, pixel_spacings, strict=True)):
        fitted_ipp = origin + affine[:3, 2] * z
        origin_error = float(np.linalg.norm(ipp - fitted_ipp))
        max_origin_error = max(max_origin_error, origin_error)
        if origin_error > worst_error:
            worst_error, worst_sop = origin_error, sops[z]
        for row, column in corner_indices:
            actual = patient_coordinate(ipp, iop, spacing, row, column)
            fitted = fitted_ipp + column * affine[:3, 0] + row * affine[:3, 1]
            corner_error = float(np.linalg.norm(actual - fitted))
            max_corner_error = max(max_corner_error, corner_error)
            if corner_error > worst_error:
                worst_error, worst_sop = corner_error, sops[z]

    if not np.isfinite((max_origin_error, max_corner_error)).all():
        raise ValueError("bounded MR grid produced nonfinite physical error")
    if worst_error > POSITION_ATOL_MM:
        raise ValueError("bounded MR grid full-volume physical error exceeds 0.001 mm")

    from_fingerprint = series_fingerprint(datasets, shape_zyx)
    if not from_fingerprint:
        raise ValueError("bounded MR grid cannot fingerprint the original ordered geometry")
    proof = {
        "algorithm": BOUNDED_MR_GRID_SCHEMA,
        "budget_mm": POSITION_ATOL_MM,
        "slice_count": count,
        "rows": rows,
        "columns": columns,
        "fixed_normal_lps": [float(value) for value in normal],
        "fitted_origin_lps": [float(value) for value in origin],
        "slice_spacing_mm": slice_spacing,
        "max_origin_error_mm": max_origin_error,
        "max_corner_error_mm": max_corner_error,
        "max_full_grid_error_mm": worst_error,
        "worst_sop_instance_uid": worst_sop,
        "source_geometry_fingerprint": from_fingerprint,
    }
    affine.flags.writeable = False
    return affine, proof
