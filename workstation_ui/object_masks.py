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
            mask[z] = body & valid & (plane >= lower) & (plane <= upper)
    if progress is not None:
        progress(len(mask))
    return mask


def propagate_seed(volume, working, z):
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
    result = working.copy()
    for direction in (-1, 1):
        previous = seed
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
            previous = np.zeros_like(previous)
            previous[roi] = region
            result[index][previous] = labels[0]
    return result


def slice_statistics(source, mask):
    axes = source.affine[:3, :3]
    area_mm2 = np.linalg.norm(np.cross(axes[:, 0], axes[:, 1]))
    voxel_ml = abs(np.linalg.det(axes)) / 1000
    rows = []
    for z, plane in enumerate(mask):
        fg = plane != 0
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

        def vector(v):
            return "(" + ",".join(format(float(x), ".17g") for x in v) + ")"

        directions = " ".join(vector(v) for v in affine[:3, :3].T)
        z, y, x = mask.shape
        header = (
            "NRRD0005\ntype: uint8\ndimension: 3\nspace: left-posterior-superior\n"
            f'sizes: {x} {y} {z}\nspace directions: {directions}\nspace units: "mm" "mm" "mm"\nencoding: gzip\n'
            f"space origin: {vector(affine[:3, 3])}\n\n"
        )
        with (directory / "mask.nrrd").open("xb") as f:
            f.write(header.encode("ascii"))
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
        (directory / "manifest.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf8"
        )
    except BaseException:
        shutil.rmtree(directory)
        raise
    return directory
