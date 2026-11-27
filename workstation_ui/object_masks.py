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


def fat_mask(source, lower=-190, upper=-30, *, progress=None):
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
    for z, (plane, ds) in enumerate(zip(source.volume, source.datasets, strict=True)):
        if progress is not None:
            progress(z)
        valid = _valid_hu_samples(plane, ds)
        # Recover tissue contours after the opening, excluding DICOM padding.
        tissue = valid & (plane > -500)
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
            mask[z] = _remove_external_pads(fat, body, body & valid & (plane > upper))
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
                ]
            )
            for row in rows:
                position = affine[:3, 3] + (row[0] - 1) * affine[:3, 2]
                writer.writerow((*row[:5], *position, row[5]))
            n = sum(row[1] for row in rows)
            valid_count = sum(row[5] for row in rows)
            mean = (
                sum(row[5] * row[4] for row in rows if row[4] is not None) / valid_count
                if valid_count
                else ""
            )
            writer.writerow(["TOTAL", n, "", sum(row[3] for row in rows), mean, "", "", "", valid_count])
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
