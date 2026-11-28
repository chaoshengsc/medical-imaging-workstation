"""Source-grid object masks, slice exports and intensity-based research candidates."""

import csv
import gzip
import json
import re
import shutil
import tempfile
from pathlib import Path

import numpy as np
from PySide6.QtGui import QImage
from scipy import ndimage

from workstation_ui.object_bundle import nrrd_header, object_integrity


def _padding_tags(dataset):
    value = getattr(dataset, "PixelPaddingValue", None)
    limit = getattr(dataset, "PixelPaddingRangeLimit", None)
    return (None if value is None else int(value), None if limit is None else int(limit))


def _valid_hu_samples(plane, dataset):
    valid = np.isfinite(plane)
    value, limit = _padding_tags(dataset)
    if value is not None:
        low, high = sorted((value, value if limit is None else limit))
        stored = dataset.pixel_array
        valid &= (stored < low) | (stored > high)
    return valid


def _remove_external_pads(fat, body, tissue_core):
    """Remove exposed fat-range islands attached to the body along a small local neck."""
    exterior = ~ndimage.binary_fill_holes(body)
    exposed = ndimage.binary_dilation(exterior)
    supported = ndimage.binary_dilation(tissue_core, structure=np.ones((3, 3), bool))
    labels, _ = ndimage.label(fat)
    rejected = np.zeros(labels.max() + 1, bool)
    for label, box in enumerate(ndimage.find_objects(labels), 1):
        region = labels[box] == label
        if region.sum() < 12 or not (region & exposed[box]).any():
            continue
        # Border-truncated structures have an unknown outer contour.
        if any(s.start == 0 or s.stop == size for s, size in zip(box, fat.shape, strict=True)):
            continue
        boundary = region & ~ndimage.binary_erosion(region)
        contact = region & supported[box]
        # A typical subcutaneous rim has distributed deep-tissue contact or encloses
        # tissue. An external pad has a long exposed surface and a short contact arc.
        if (contact.sum() >= 0.16 * boundary.sum()
                or (ndimage.binary_fill_holes(region) & ~region & tissue_core[box]).any()):
            continue
        points = np.argwhere(contact)
        span = float(np.linalg.norm(np.ptp(points, axis=0))) if points.size else 0.0
        if (span < 0.5 * np.linalg.norm(np.asarray(region.shape) - 1)
                and (region & exposed[box]).sum() >= 0.45 * boundary.sum()):
            rejected[label] = True
    return fat & ~rejected[labels]


def _continuous_ridge(mask, axis, minimum_pixels):
    ridges, _ = ndimage.label(mask, structure=np.ones((3, 3), dtype=bool))
    return any(
        ridge[axis].stop - ridge[axis].start >= minimum_pixels
        for ridge in ndimage.find_objects(ridges)
    )


def _mark_paired_rails(rails, body, shells):
    """Two long parallel rails must bracket a separate compact body in their common span."""
    for first, (index, axis, box) in enumerate(rails):
        for other, other_axis, other_box in rails[first + 1:]:
            if axis != other_axis:
                continue
            a, b = box[axis], other_box[axis]
            start, end = max(a.start, b.start), min(a.stop, b.stop)
            if end - start < .5 * min(a.stop - a.start, b.stop - b.start):
                continue
            left, right = sorted((box[1 - axis], other_box[1 - axis]), key=lambda s: s.start)
            line = body.take((start + end) // 2, axis=axis)
            if left.stop < right.start and line[left.stop:right.start].any():
                shells[[index, other]] = True


def _mark_outer_fragments(weak, shell, body, valid, plane, spacing_yx, labels, rejected):
    """A low-density edge must connect to isolated apparatus outside the patient-facing rail."""
    wide, _ = ndimage.label(valid & (plane > -900))
    device_only = np.zeros(wide.max() + 1, dtype=bool)
    device_only[wide[shell]] = True
    device_only[wide[body]] = False
    device_only[0] = False
    if not device_only.any():
        return
    nearest_body = ndimage.distance_transform_edt(
        ~body, sampling=spacing_yx, return_distances=False, return_indices=True
    )
    for index, box in weak:
        points = np.argwhere(labels[box] == index) + [box[0].start, box[1].start]
        axis = np.argmax(np.ptp(points, axis=0) * spacing_yx)
        points = points[np.argsort(points[:, axis], kind="stable")]
        # Check the middle and both quarters. One grazing ray cannot reject a whole edge.
        for point in points[[len(points) // 4, len(points) // 2, 3 * len(points) // 4]]:
            group = wide[tuple(point)]
            if not device_only[group]:
                break
            target = nearest_body[:, point[0], point[1]]
            line = np.rint(np.linspace(point, target, int(np.max(np.abs(point - target))) + 1)).astype(int)
            hits = np.flatnonzero(shell[tuple(line.T)] & (wide[tuple(line.T)] == group))
            if not hits.size or np.linalg.norm((line[hits[0]] - point) * spacing_yx) > 12:
                break
        else:
            rejected[index] = True


def _exclude_detached_shells(valid, plane, spacing_yx):
    """Discard thin shells across an air gap from a separate compact body."""
    tissue = valid & (plane > -500)
    labels, count = ndimage.label(tissue)
    if count < 2:
        return tissue
    sizes = np.bincount(labels.ravel())
    compact = np.zeros(count + 1, dtype=bool)
    shells = np.zeros(count + 1, dtype=bool)
    rails, weak = [], []
    # Work before opening so partial-volume edge and core stay together.
    for index, box in enumerate(ndimage.find_objects(labels), 1):
        height, width = (axis.stop - axis.start for axis in box)
        height_mm, width_mm = height * spacing_yx[0], width * spacing_yx[1]
        span_mm = max(height_mm, width_mm)
        sparse = sizes[index] * 4 < height * width
        if not sparse and span_mm <= 3 * min(height_mm, width_mm):
            compact[index] = min(height_mm, width_mm) >= 10
            continue
        clipped = any(s.start == 0 or s.stop == size for s, size in zip(box, plane.shape, strict=True))
        if span_mm < 5:
            continue
        region = labels[box] == index
        hu = plane[box]
        if span_mm < 30:
            # Partial-volume edging of low-density apparatus is air-dominated.
            # Short normal soft tissue, truncated regions and solid fat stay eligible.
            if (not clipped and sizes[index] < height * width / 2
                    and np.count_nonzero(region & (hu < -200)) * 2 > sizes[index]
                    and not (region & (hu > 100)).any()
                    and 2 * ndimage.distance_transform_edt(np.pad(region, 1), sampling=spacing_yx).max() <= 3):
                weak.append((index, box))
            continue
        moderate = region & (hu > 100)
        majority_dense = np.count_nonzero(moderate) * 2 > sizes[index]
        bright = region & (hu > 200)
        if not majority_dense and not bright.any():
            continue
        # Pad the bounding box with air to measure physical thickness at its edges.
        diameter_mm = 2 * ndimage.distance_transform_edt(
            np.pad(region, 1), sampling=spacing_yx
        ).max()
        if diameter_mm >= span_mm / 8:
            continue
        axis = 0 if height_mm >= width_mm else 1
        span_pixels = span_mm / spacing_yx[axis]
        if sparse and majority_dense:
            shells[index] = True
        elif diameter_mm <= 6 and _continuous_ridge(bright, axis, span_pixels / 2):
            shells[index] = True
        if (not clipped and majority_dense and span_mm >= 60 and diameter_mm <= 8
                and _continuous_ridge(moderate, axis, .8 * span_pixels)):
            rails.append((index, axis, box))
    if not compact.any() or (not shells.any() and len(rails) < 2):
        return tissue
    body = compact[labels]
    _mark_paired_rails(rails, body, shells)
    if not shells.any():
        return tissue
    distance_mm = ndimage.distance_transform_edt(~body, sampling=spacing_yx)
    shells[np.unique(labels[distance_mm < 5])] = False
    if weak and shells.any():
        _mark_outer_fragments(weak, shells[labels], body, valid, plane, spacing_yx, labels, shells)
    return tissue & ~shells[labels]


def _exclude_air_transitions(fat, plane, valid, spacing_yx):
    """Suppress a resolved air-to-soft-tissue ramp passing through fat-range HU."""
    # The three outward samples and two inward samples must lie on acquired pixels.
    # Coarse/native grids without a short physical profile retain their original candidates.
    if min(plane.shape) < 7 or min(spacing_yx) > 1:
        return fat
    air = valid & (plane < -650)
    # Extend the core only inside a fully observed gas pocket. External air,
    # cropped pockets, and pockets communicating with padding keep the original
    # interface rule to avoid eroding peripheral subcutaneous fat.
    mixed = valid & (plane < -450)
    pockets, count = ndimage.label(mixed | ~valid, structure=np.ones((3, 3), bool))
    enclosed = np.ones(count + 1, dtype=bool)
    enclosed[0] = False
    enclosed[pockets[~valid]] = False
    for border in (pockets[0], pockets[-1], pockets[:, 0], pockets[:, -1]):
        enclosed[border] = False
    if enclosed.any():
        expanded = ndimage.binary_dilation(air, iterations=2, mask=mixed)
        air |= expanded & enclosed[pockets]
    gas_core = ndimage.binary_erosion(air)
    if not gas_core.any():
        return fat
    target = fat & (plane >= -190) & (plane <= -30)
    # A nearby resolved fat patch supports genuine subcutaneous or pericavitary fat.
    possible = target & ndimage.maximum_filter(gas_core, size=7, mode="constant")
    if not possible.any():
        return fat
    fat_hu = valid & (plane >= -190) & (plane <= -30)
    neighbors = ndimage.convolve(fat_hu.astype(np.uint8), np.ones((3, 3), np.uint8), mode="constant")
    core = fat_hu & (neighbors >= 7)
    if core.any():
        possible &= ndimage.distance_transform_edt(~core, sampling=spacing_yx) > 1
    y, x = np.where(possible[3:-3, 3:-3])
    if not len(y):
        return fat
    y, x = y + 3, x + 3
    center = plane[y, x]
    remove = np.zeros(len(y), dtype=bool)
    for dy, dx in ((0, 1), (0, -1), (1, 0), (-1, 0), (1, 1), (-1, -1), (1, -1), (-1, 1)):
        if np.hypot(dy * spacing_yx[0], dx * spacing_yx[1]) > 1:
            continue
        a1, a2 = plane[y + dy, x + dx], plane[y + 2*dy, x + 2*dx]
        t1, t2 = plane[y - dy, x - dx], plane[y - 2*dy, x - 2*dx]
        acquired = (valid[y + dy, x + dx] & valid[y + 2*dy, x + 2*dx]
                    & valid[y - dy, x - dx] & valid[y - 2*dy, x - 2*dx])
        remove |= (acquired & gas_core[y + 3*dy, x + 3*dx]
                   & (a1 > -700) & (a1 < -190) & (a1 < center - 65) & (a2 < a1)
                   & (t1 > -30) & (t1 > center + 45) & (np.maximum(t1, t2) > 0))
    result = fat.copy()
    result[y[remove], x[remove]] = False
    return result


def _exclude_supported_marrow(fat, plane, valid, spacing_yx):
    """Soft-tissue measurement only: exclude narrow marrow spaces with closed mineralized walls."""
    if not fat.any():
        return fat
    mineral = valid & (plane >= 250)
    # Eight-connected escape paths keep diagonal breaks and cropped/open cortex open.
    enclosed = ndimage.binary_fill_holes(mineral, structure=np.ones((3, 3), bool)) & ~mineral
    if not (enclosed & fat).any():
        return fat
    labels, count = ndimage.label(enclosed)
    exclude = np.zeros(count + 1, dtype=bool)
    boxes = ndimage.find_objects(labels)
    pixel_area = np.prod(spacing_yx)
    for index in np.unique(labels[enclosed & fat]):
        box = boxes[index - 1]
        cavity = labels[box] == index
        interior = ndimage.binary_fill_holes(cavity)
        if not valid[box][interior].all():
            continue
        depth = ndimage.distance_transform_edt(np.pad(interior, 1), sampling=spacing_yx)[1:-1, 1:-1]
        # A mineralized perimeter alone can surround a neural canal or contrast-filled vessel.
        # Require trabecular-density tissue away from the wall and spare wide cavities.
        if depth.max() <= 5 and np.count_nonzero(interior & (depth >= 1) & (plane[box] >= 130)) * pixel_area >= 1:
            exclude[index] = True
    return fat & ~exclude[labels]


def fat_mask(source, lower=-190, upper=-30, *, progress=None, soft_tissue_only=False):
    if (
        source.modality != "CT"
        or source.intensity_unit != "HU"
        or not source.geometry.hu_calibrated
        or source.affine is None
        or source.source_binding is None
    ):
        raise ValueError(
            "需要具有 HU 标定和完整患者空间的 CT / Calibrated, spatially bound CT required"
        )
    if not -1024 <= lower <= upper <= 3071:
        raise ValueError("HU 范围无效 / Invalid HU range")
    mask = np.zeros(source.volume.shape, dtype=np.uint8)
    spacing_yx = np.linalg.norm(source.affine[:3, [1, 0]], axis=0)
    for z, (plane, ds) in enumerate(zip(source.volume, source.datasets, strict=True)):
        if progress is not None:
            progress(z)
        valid = _valid_hu_samples(plane, ds)
        # Recover tissue contours after the opening, excluding DICOM padding.
        tissue = _exclude_detached_shells(valid, plane, spacing_yx)
        labels, count = ndimage.label(ndimage.binary_opening(tissue))
        if count:
            # Detached limbs have independent tissue cores. Reject isolated low-HU pads
            # and thin, elongated table profiles rather than keeping just one component.
            support = np.zeros(count + 1, dtype=bool)
            for component, box in enumerate(ndimage.find_objects(labels), 1):
                if box is None:
                    continue
                region = labels[box] == component
                h, w = region.shape
                if (
                    min(h, w) >= 3
                    and max(h, w) <= 8 * min(h, w)
                    and np.any(region & (plane[box] > upper))
                ):
                    support[component] = True
            body = ndimage.binary_fill_holes(ndimage.binary_dilation(support[labels]) & tissue)
            fat = body & valid & (plane >= lower) & (plane <= upper)
            fat = _remove_external_pads(fat, body, body & valid & (plane > upper))
            fat = _exclude_air_transitions(fat, plane, valid, spacing_yx)
            if soft_tissue_only:
                fat = _exclude_supported_marrow(fat, plane, valid, spacing_yx)
            mask[z] = fat
    if progress is not None:
        progress(len(mask))
    return mask


def propagate_seed(volume, working, z, *, affine=None):
    """Track one object bidirectionally in native slices, stopping on ambiguous edges."""
    seed = working[z] != 0
    _, components = ndimage.label(seed)
    labels = np.unique(working[z][seed])
    if components != 1 or seed.sum() < 4 or len(labels) != 1:
        raise ValueError(
            "请在当前原始切片绘制一个连续的实心对象（至少 4 像素）。 / Draw one filled object on the source slice."
        )
    values = volume[z][seed]
    lo, hi = np.percentile(values, [2, 98])
    # Compare with a narrow band around the seed, independent of scanner zero point.
    shell = ndimage.binary_dilation(seed, iterations=2) & ~seed
    outside = volume[z][shell & np.isfinite(volume[z])]
    if not np.isfinite(values).all() or not outside.size:
        raise ValueError("种子周围缺少有效的强度边界 / Missing local seed boundary")
    contrast = abs(float(np.median(outside)) - float(np.median(values)))
    tolerance = max(1e-5, (hi - lo) * 0.35, contrast * 0.10)
    axes = np.eye(3) if affine is None else np.asarray(affine, float)[:3, :3]
    if axes.shape != (3, 3) or not np.isfinite(axes).all() or abs(np.linalg.det(axes)) < 1e-12:
        raise ValueError("需要有效的来源体素空间 / Valid source geometry required")
    xy_axes = axes[:, :2]
    slice_pitch = np.linalg.norm(axes[:, 2])
    result = working.copy()
    for direction in (-1, 1):
        previous = seed
        last_shift = np.zeros(3)
        for index in range(z + direction, len(volume) if direction > 0 else -1, direction):
            if working[index].any():
                break  # another manually painted slice is an immutable stop
            margin = max(3, min(18, int(np.sqrt(previous.sum()) * 0.3)))
            yy, xx = np.nonzero(previous)
            roi = np.s_[
                max(0, yy.min() - margin) : yy.max() + margin + 1,
                max(0, xx.min() - margin) : xx.max() + margin + 1,
            ]
            plane = volume[index][roi]
            prev = previous[roi]
            components, _ = ndimage.label((plane >= lo - tolerance) & (plane <= hi + tolerance))
            hits = np.bincount(components[prev].ravel())
            if hits.size < 2:
                break
            best = 1 + int(hits[1:].argmax())
            region = components == best
            area = int(region.sum())
            overlap = hits[best]
            if (
                overlap < 0.4 * min(area, prev.sum())
                or not 0.2 <= area / prev.sum() <= 2.25
                or np.count_nonzero(hits[1:] >= 0.3 * overlap) > 1
            ):
                break
            # A component flowing beyond the search window has no local boundary.
            if region[0].any() or region[-1].any() or region[:, 0].any() or region[:, -1].any():
                break
            before_yx = np.argwhere(prev)
            center_shift = np.argwhere(region).mean(axis=0) - before_yx.mean(axis=0)
            shift = xy_axes @ center_shift[::-1]
            innovation = shift - last_shift
            distance = np.linalg.norm(innovation)
            if distance > 1e-6:
                # Bound sudden changes of track in patient space using the object's
                # own extent along the direction of the unexpected motion.
                unit = innovation / distance
                projected = before_yx[:, ::-1] @ (xy_axes.T @ unit)
                radius = 2 * np.std(projected)
                pixel_pitch = np.linalg.norm(xy_axes.T @ unit)
                limit = min(0.27 * radius, 1.25 * max(slice_pitch, pixel_pitch))
                if distance > limit:
                    break
            last_shift = shift
            previous = np.zeros_like(previous)
            previous[roi] = region
            result[index][previous] = labels[0]
    return result


def slice_statistics(source, mask, *, indices=None):
    axes = source.affine[:3, :3]
    area_mm2 = np.linalg.norm(np.cross(axes[:, 0], axes[:, 1]))
    voxel_ml = abs(np.linalg.det(axes)) / 1000
    rows = []
    for z in range(len(mask)) if indices is None else indices:
        fg = mask[z] != 0
        n = int(fg.sum())
        mean, valid_count = None, 0
        if n and source.intensity_unit == "HU" and source.geometry.hu_calibrated:
            hu = source.volume[z]
            usable = fg & _valid_hu_samples(hu, source.datasets[z])
            valid_count = int(usable.sum())
            if valid_count:
                mean = float(hu[usable].mean(dtype=np.float64))
        rows.append((z + 1, n, n * area_mm2, n * voxel_ml, mean, valid_count))
    return rows


def export_object(parent, source, mask, name, *, details):
    """Create an exclusively owned export; partial failures clean up only this new path."""
    if source.affine is None or source.source_binding is None or mask.shape != source.volume.shape:
        raise ValueError("需要同一来源影像的完整空间 / Bound source grid required")
    if mask.dtype != np.uint8:
        raise ValueError("Expected uint8 mask")
    safe = re.sub(r"[^\w-]+", "_", name, flags=re.UNICODE).strip("_")[:48] or "object"
    directory = Path(tempfile.mkdtemp(prefix=safe + "-", dir=parent))
    try:
        slices = directory / "slices"
        slices.mkdir()
        affine = source.affine

        z, y, x = mask.shape
        with (directory / "mask.nrrd").open("xb") as f:
            f.write(nrrd_header(mask.shape, affine))
            with gzip.GzipFile(fileobj=f, mode="wb") as stream:
                for plane in mask:
                    stream.write(np.ascontiguousarray(plane))
        rows = slice_statistics(source, mask)
        trace_columns = ("method_version", "measurement_scope") if "measurement_scope" in details else ()
        trace_values = tuple(details.get(key, "") for key in trace_columns)
        with (directory / "measurements.csv").open("x", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(
                [
                    "slice_1_based",
                    "voxels",
                    "area_mm2",
                    "volume_ml",
                    "mean_hu",
                    "origin_l_mm",
                    "origin_p_mm",
                    "origin_s_mm",
                    "valid_hu_voxels",
                    *trace_columns,
                ]
            )
            for row in rows:
                position = affine[:3, 3] + (row[0] - 1) * affine[:3, 2]
                writer.writerow((*row[:5], *position, row[5], *trace_values))
            n = sum(row[1] for row in rows)
            valid_count = sum(row[5] for row in rows)
            mean = (
                sum(row[5] * row[4] for row in rows if row[4] is not None) / valid_count
                if valid_count
                else ""
            )
            writer.writerow(["TOTAL", n, "", sum(row[3] for row in rows), mean, "", "", "", valid_count, *trace_values])
        for i, plane in enumerate(mask, 1):
            pixels = np.ascontiguousarray((plane != 0).astype(np.uint8) * 255)
            image = QImage(pixels.data, x, y, x, QImage.Format_Grayscale8)
            if not image.save(str(slices / f"{i:05}.png")):
                raise OSError("PNG write failed")
        meta = {
            "name": name,
            "shape_zyx": list(mask.shape),
            "affine_xyz_to_lps_mm": affine.tolist(),
            "source_binding": source.source_binding,
            "geometry_binding": source.geometry_binding,
            "slice_sop_instance_uids": [str(ds.SOPInstanceUID) for ds in source.datasets],
            # One stored-value pair per source slice, aligned with slice_sop_instance_uids.
            "dicom_pixel_padding": {
                "fields": ["PixelPaddingValue", "PixelPaddingRangeLimit"],
                "units": "stored",
                "by_slice": [_padding_tags(ds) for ds in source.datasets],
            },
            "slice_order": "00001.png = mask[0]; PNG foreground 255; NRRD retains label values",
            **details,
        }
        if details.get("lesion_id"):
            meta.update(object_integrity(source, mask))
        (directory / "manifest.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf8"
        )
    except BaseException:
        shutil.rmtree(directory)
        raise
    return directory
