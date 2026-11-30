"""Source-grid object masks, slice exports and intensity-based research candidates."""

import csv
import gzip
import json
import re
import shutil
import tempfile
from functools import lru_cache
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


def _exclude_bracketed_support(fat, plane, valid, spacing_yx, tissue):
    """Remove an aerated, detached end support only when two observed rails bracket it and the body."""
    if not fat.any() or min(spacing_yx) < .25 or max(spacing_yx) > 1.5:
        return fat
    neighbors = np.ones((3, 3), bool)
    acquired = valid & (plane > -500)
    hardware = acquired & ~tissue
    if not hardware.any():
        return fat
    rail_labels, count = ndimage.label(hardware, structure=neighbors)
    if count < 2:
        return fat
    rails = []
    for i, box in enumerate(ndimage.find_objects(rail_labels), 1):
        rail = rail_labels[box] == i
        span = np.array(rail.shape) * spacing_yx
        if max(span) < 40 or np.count_nonzero(rail & (plane[box] >= 180)) < .2 * rail.sum():
            continue
        points = (np.argwhere(rail) + [s.start for s in box]) * spacing_yx
        values, vectors = np.linalg.eigh(np.cov(points.T))
        if values[1] < 36 * max(values[0], 1e-6):
            continue
        radius = ndimage.distance_transform_edt(np.pad(rail, 1), sampling=spacing_yx).max()
        if radius <= 4:
            rails.append((points, vectors[:, 1]))
    if len(rails) < 2:
        return fat

    labels, count = ndimage.label(acquired, structure=neighbors)
    area = float(np.prod(spacing_yx))
    sizes = np.bincount(labels.ravel(), minlength=count + 1)
    boxes = ndimage.find_objects(labels)
    # A sizeable mineral-bearing component supplies an anatomical anchor. If
    # several are present, no independent structure is rejected on this plane.
    mineral = np.bincount(labels[valid & (plane >= 250)], minlength=count + 1)
    anchors = np.flatnonzero((sizes * area >= 1500) & (mineral * area >= 150))
    anchors = anchors[anchors != 0]
    if len(anchors) != 1:
        return fat
    body_id = anchors[0]
    body = labels == body_id
    body_points = np.argwhere(body) * spacing_yx
    broad, _ = ndimage.label(valid & (plane > -700), structure=neighbors)
    body_broad = np.unique(broad[body])
    result = fat.copy()
    for i in np.unique(labels[fat]):
        if i == 0 or i == body_id or sizes[i] * area < 150 or sizes[i] > .25 * sizes[body_id]:
            continue
        box = boxes[i - 1]
        margin = np.ceil(2 / np.asarray(spacing_yx)).astype(int)
        if any(s.start <= gap or s.stop + gap >= size for s, gap, size in zip(box, margin, valid.shape, strict=True)):
            continue
        crop = tuple(slice(s.start - gap, s.stop + gap) for s, gap in zip(box, margin, strict=True))
        region = labels[crop] == i
        hu = plane[crop]
        if (not valid[crop].all() or np.any(hu[region] >= 100)
                or np.isin(broad[crop][region], body_broad).any()):
            continue
        inside = ndimage.binary_fill_holes(region, structure=neighbors)
        if np.any(inside & ~region & (hu < -600)):
            continue
        # Body fat and peripheral air gradients alone cannot trigger rejection:
        # require a resolved, very-low attenuation focus inside the material.
        depth = ndimage.distance_transform_edt(region, sampling=spacing_yx)
        pores, _ = ndimage.label(region & (depth >= 3) & (hu <= -250), structure=neighbors)
        pore_sizes = np.bincount(pores.ravel())[1:]
        # Distributed porosity is stronger evidence than an isolated low-HU speck.
        if np.count_nonzero(pore_sizes * area >= 1) < 2:
            continue
        # Preserve a resolved solid soft-tissue core despite surrounding fat or air-like samples.
        solid = region & (depth >= 2) & (hu >= 20)
        if ndimage.distance_transform_edt(solid, sampling=spacing_yx).max() >= 3:
            continue
        points = (np.argwhere(region) + [s.start for s in crop]) * spacing_yx
        for first, (ra, axis_a) in enumerate(rails):
            for rb, axis_b in rails[first + 1:]:
                alignment = float(axis_a @ axis_b)
                if abs(alignment) < .94:
                    continue
                axis = axis_a + np.sign(alignment) * axis_b
                axis /= np.linalg.norm(axis)
                normal = np.array([-axis[1], axis[0]])
                left, right = sorted((ra @ normal, rb @ normal), key=np.mean)
                p, main = points @ normal, body_points @ normal
                if min(p.min(), main.min()) <= left.max() or max(p.max(), main.max()) >= right.min():
                    continue
                aa, bb = ra @ axis, rb @ axis
                start, end = max(aa.min(), bb.min()), min(aa.max(), bb.max())
                if end - start < .5 * min(np.ptp(aa), np.ptp(bb)):
                    continue
                along, anatomical = points @ axis, body_points @ axis
                # The object crosses the common ends of both rails, beyond the
                # body with a measured gap, and remains between the two rails.
                at_low = (along.max() + 3 < anatomical.min()
                          and along.min() <= min(aa.min(), bb.min()) <= start <= along.max())
                at_high = (along.min() - 3 > anatomical.max()
                           and along.min() <= end <= max(aa.max(), bb.max()) <= along.max())
                if at_low or at_high:
                    result[crop] &= ~region
                    break
            else:
                continue
            break
    return result


def _stack_component_test(source, *, air):
    """Lazily check 26-connected native components containing proposed support or gas samples."""
    neighbors = np.ones((3, 3), bool)

    @lru_cache(maxsize=5)
    def plane_regions(z):
        hu = source.volume[z]
        valid = _valid_hu_samples(hu, source.datasets[z])
        medium = ((hu < -400) | ~valid) if air else (valid & (hu > -700))
        labels, _ = ndimage.label(medium, structure=neighbors)
        return labels, ndimage.find_objects(labels), valid

    # Only traverse components reached from a proposed decision. Cache the
    # verdict for every visited component; limit full-plane buffers to five.
    enclosed = {}

    def check_node(node):
        if node in enclosed:
            return enclosed[node]
        pending = [node]
        seen = set()
        safe = True
        while pending:
            item = pending.pop()
            if item in seen:
                continue
            if item in enclosed:
                safe = enclosed[item]
                break
            seen.add(item)
            z, component = item
            labels, boxes, valid = plane_regions(z)
            box = boxes[component - 1]
            if any(axis.start == 0 or axis.stop == end for axis, end in zip(box, valid.shape, strict=True)):
                safe = False
                break
            crop = tuple(slice(axis.start - 1, axis.stop + 1) for axis in box)
            region = labels[crop] == component
            near = ndimage.binary_dilation(region, structure=neighbors)
            unknown = np.any(near & ~valid[crop])
            connected_to_dense_tissue = not air and np.any(region & (source.volume[z][crop] >= 100))
            if unknown or connected_to_dense_tissue:
                safe = False
                break
            for adjacent in (z - 1, z + 1):
                if not 0 <= adjacent < len(source.volume):
                    continue
                other, _, observed = plane_regions(adjacent)
                if np.any(near & ~observed[crop]):
                    safe = False
                    break
                overlap = np.unique(other[crop][near])
                pending.extend((adjacent, int(index)) for index in overlap if index)
            if not safe:
                break
        enclosed.update(dict.fromkeys(seen, safe))
        return safe

    def test(z, pixels):
        labels, _, _ = plane_regions(z)
        ids, inverse = np.unique(labels.ravel()[pixels], return_inverse=True)
        flags = np.asarray([bool(i) and check_node((z, int(i))) for i in ids], dtype=bool)
        return flags[inverse]

    return test


def _nearby_air_is_enclosed(pocket, crop, hu, internal_air, spacing_yx, stack_air_test, z):
    """Confirm the actual gas used by this attenuation dip is internal in the acquired volume."""
    margin = np.ceil(8 / np.asarray(spacing_yx)).astype(int)
    search = tuple(slice(max(0, axis.start - gap), min(limit, axis.stop + gap))
                   for axis, gap, limit in zip(crop, margin, internal_air.shape, strict=True))
    local = tuple(slice(axis.start - outer.start, axis.stop - outer.start)
                  for axis, outer in zip(crop, search, strict=True))
    centers = np.zeros(internal_air[search].shape, bool)
    centers[local] = pocket & (hu <= -250)
    distance = ndimage.distance_transform_edt(~centers, sampling=spacing_yx)
    y, x = np.where(internal_air[search] & (distance <= 8))
    if not len(y):
        return False
    pixels = np.ravel_multi_index((y + search[0].start, x + search[1].start), internal_air.shape)
    return bool(stack_air_test(z, pixels).all())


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


def _exclude_internal_gas_rims(fat, plane, valid, spacing_yx):
    """Remove unresolved fat-range transitions inside bounded, gas-rich soft-tissue cavities."""
    if min(plane.shape) < 7 or max(spacing_yx) > 1 or not fat.any():
        return fat
    tissue_or_gas = valid & (plane <= -30)
    # Eight-connected escape paths protect cavities opening to the FOV or padding.
    neighbors = np.ones((3, 3), bool)
    labels, count = ndimage.label(tissue_or_gas | ~valid, structure=neighbors)
    gas = valid & (plane < -400)
    gas_count = np.bincount(labels[gas], minlength=count + 1)
    size = np.bincount(labels.ravel(), minlength=count + 1)
    eligible = (gas_count * np.prod(spacing_yx) >= 1) & (gas_count * 4 >= size)
    eligible[0] = False
    eligible[labels[~valid]] = False
    for border in (labels[0], labels[-1], labels[:, 0], labels[:, -1]):
        eligible[border] = False
    if not eligible.any():
        return fat
    pocket = eligible[labels]
    # Require an acquired intermediate band between gas and the fat-range rim.
    # Nearby gas across a soft-tissue septum does not qualify.
    low = pocket & (plane < -190)
    gas &= pocket
    transition = ndimage.binary_dilation(gas, structure=neighbors, iterations=2, mask=low) & low & ~gas
    if not transition.any():
        return fat
    fat_hu = valid & (plane >= -190) & (plane <= -30)
    rim = ndimage.binary_dilation(
        transition, iterations=3, mask=pocket & (transition | fat_hu)
    ) & fat & fat_hu
    if not rim.any():
        return fat
    # Distance is in patient space. A locally resolved fat plateau survives even
    # in a cavity containing gas; a pure sharp air/fat edge lacks the intermediate band.
    near_band = ndimage.distance_transform_edt(~transition, sampling=spacing_yx) <= 1.5
    near_gas = ndimage.distance_transform_edt(~gas, sampling=spacing_yx) <= 2.5
    fat_neighbors = ndimage.convolve(fat_hu.astype(np.uint8), neighbors.astype(np.uint8), mode="constant")
    return fat & ~(rim & near_band & near_gas & (fat_neighbors < 7))


def _exclude_small_gas_pockets(fat, plane, valid, spacing_yx, stack_air_test=None, z=0):
    """Exclude a thin HU-range rim around a compact, air-supported internal attenuation dip."""
    if min(plane.shape) < 15 or min(spacing_yx) < .25 or max(spacing_yx) > 1.05:
        return fat
    target = fat & (plane >= -190) & (plane <= -30)
    air = valid & (plane < -650)
    if not target.any() or not air.any():
        return fat

    neighbors = np.ones((3, 3), bool)
    free = ~valid | (plane < -400)
    border = np.zeros_like(valid)
    border[[0, -1], :] = True
    border[:, [0, -1]] = True
    exterior = ndimage.binary_propagation((border & free) | ~valid, mask=free, structure=neighbors)
    internal_air = air & ~exterior
    if not internal_air.any():
        return fat
    air_distance = ndimage.distance_transform_edt(~internal_air, sampling=spacing_yx)
    area = float(np.prod(spacing_yx))
    low = valid & (plane <= -250) & (air_distance <= 8)
    if np.count_nonzero(low) < 2:
        return fat

    # An open contact or a diagonal path to another fat depot belongs to the
    # same component. Never trim part of an otherwise resolved fat compartment.
    labels, count = ndimage.label((valid & (plane <= -30)) | ~valid, structure=neighbors)
    sizes = np.bincount(labels.ravel(), minlength=count + 1)
    candidates = np.unique(labels[low])
    candidates = candidates[(candidates > 0) & (sizes[candidates] * area <= 40)]
    if not len(candidates):
        return fat
    outside_distance = ndimage.distance_transform_edt(~(exterior | border), sampling=spacing_yx)
    boxes = ndimage.find_objects(labels)
    result = fat.copy()
    for index in candidates:
        box = boxes[index - 1]
        if any(axis.start == 0 or axis.stop == end for axis, end in zip(box, plane.shape, strict=True)):
            continue
        span = [(axis.stop - axis.start) * step for axis, step in zip(box, spacing_yx, strict=True)]
        if np.hypot(*span) > 9:
            continue
        crop = tuple(slice(axis.start - 1, axis.stop + 1) for axis in box)
        pocket = labels[crop] == index
        if not (pocket & target[crop]).any() or (outside_distance[crop][pocket] <= 7).any():
            continue
        hu = plane[crop]
        # Two contiguous acquired low-HU samples guard against one noisy voxel.
        center = pocket & (hu <= -250)
        paired = center & (ndimage.convolve(center.astype(np.uint8), neighbors.astype(np.uint8),
                                             mode="constant") >= 2)
        if paired.sum() < 2 or paired.sum() * area < .4:
            continue
        # Distinct soft-tissue backing distinguishes an isolated dip from an
        # open mucosal/fat boundary or a mineralized cavity.
        wall = ndimage.binary_dilation(pocket, structure=neighbors) & ~pocket
        if not valid[crop][wall].all() or not 0 <= np.median(hu[wall]) <= 150:
            continue
        below_range = pocket & (hu < -190)
        band = pocket & ~below_range
        width = ndimage.distance_transform_edt(band, sampling=spacing_yx)
        to_core = ndimage.distance_transform_edt(~below_range, sampling=spacing_yx)
        if width.max() <= 1 and to_core[band].max() <= 2:
            if stack_air_test is not None and not _nearby_air_is_enclosed(
                pocket, crop, hu, internal_air, spacing_yx, stack_air_test, z
            ):
                continue
            result[crop] &= ~(band & target[crop])
    return result


def _exclude_native_ray_ramps(fat, plane, valid, spacing_yx, outside, distance, target):
    """Exclude native air-to-tissue ramps along the eight in-plane directions."""
    sy, sx = spacing_yx
    y, x = np.where(fat & target & (distance < 6))
    if not len(y):
        return fat
    plateau = ndimage.binary_erosion(target, structure=np.ones((3, 3), bool))
    if plateau.any():
        safe = ndimage.distance_transform_edt(~plateau, sampling=spacing_yx)[y, x] > 1
        y, x = y[safe], x[safe]
    rim = np.zeros_like(fat)
    for dy, dx in ((0, 1), (0, -1), (1, 0), (-1, 0), (1, 1), (-1, -1), (1, -1), (-1, 1)):
        step = np.hypot(dy * sy, dx * sx)
        length = int(np.ceil(5.2 / step))
        safe = ((y >= length * abs(dy)) & (y < plane.shape[0] - length * abs(dy))
                & (x >= length * abs(dx)) & (x < plane.shape[1] - length * abs(dx)))
        yy, xx = y[safe], x[safe]
        if not len(yy) or length < 3:
            continue
        # Bound native-ray buffers on high-resolution or heterogeneous slices.
        for start in range(0, len(yy), 4096):
            ray_y, ray_x = yy[start:start + 4096], xx[start:start + 4096]
            index = np.arange(length + 1)[:, None]
            oy, ox = ray_y - index * dy, ray_x - index * dx
            iy, ix = ray_y + index * dy, ray_x + index * dx
            outward, inward = plane[oy, ox].astype(np.float32), plane[iy, ix].astype(np.float32)
            air_hit = outside[oy, ox] & (outward < -700)
            backing = (inward > 6) & valid[iy, ix]
            support = backing[:-2] & backing[1:-1] & backing[2:]
            oi, ii = air_hit.argmax(axis=0), support.argmax(axis=0)
            outer_part, inner_part = index[1:] <= oi, index[1:] <= ii
            visible = (air_hit.any(axis=0) & support.any(axis=0) & (oi >= 2)
                       & ((oi + ii) * step < 6.6))
            visible &= (~outer_part | (valid[oy[1:], ox[1:]] & (-np.diff(outward, axis=0) > 6 * step))).all(axis=0)
            visible &= (~inner_part | (valid[iy[1:], ix[1:]] & (np.diff(inward, axis=0) > 5 * step))).all(axis=0)
            visible &= ((outward[1:] < -190) & (outward[1:] > -600) & outer_part).any(axis=0)
            visible &= inward[ii + 1, np.arange(len(ray_y))] >= 8
            rim[ray_y[visible], ray_x[visible]] = True
    if not rim.any():
        return fat
    # A repeatedly observed ramp along the same surface is stronger evidence than a single ray.
    labels, _ = ndimage.label(rim, structure=np.ones((3, 3), bool))
    coherent = rim & (np.bincount(labels.ravel())[labels] * sy * sx >= 1.2)
    # Preserve the dermal edge of a broad subcutaneous adipose depot. Inspect surrounding
    # acquired tissue outside the 5.2-mm profile, using a 6–14 mm patient-space annulus.
    ry, rx = int(np.ceil(14 / sy)), int(np.ceil(14 / sx))
    yy, xx = np.ogrid[-ry:ry+1, -rx:rx+1]
    radius_sq = (yy * sy)**2 + (xx * sx)**2
    ring = (radius_sq >= 6**2) & (radius_sq <= 14**2)
    min_tissue = 0.15 * np.count_nonzero(ring)
    tissue = valid & (plane >= -190)
    for y0, x0 in np.argwhere(coherent):
        if y0 < ry or y0 + ry >= plane.shape[0] or x0 < rx or x0 + rx >= plane.shape[1]:
            coherent[y0, x0] = False
            continue
        crop = np.s_[y0-ry:y0+ry+1, x0-rx:x0+rx+1]
        backing = ring & tissue[crop]
        count = np.count_nonzero(backing)
        if count < min_tissue or np.count_nonzero(target[crop] & backing) * 2 >= count:
            coherent[y0, x0] = False
    return fat & ~coherent


def _surface_profile_votes(image, observed, outside, y, x, normal, spacing):
    """Sample the exterior-to-interior attenuation along a native physical normal."""
    sy, sx = spacing
    ny, nx = normal
    offsets = np.arange(-5.0, 8.0, 0.5)
    cy = y[None, :] + offsets[:, None] * ny / sy
    cx = x[None, :] + offsets[:, None] * nx / sx
    coordinates = np.stack((cy, cx))
    hu = ndimage.map_coordinates(image, coordinates, order=1, mode="constant", cval=0, prefilter=False)
    # Interpolation alone can fabricate an intermediate value across a hard air/fat step.
    native = ndimage.map_coordinates(image, coordinates, order=0, mode="constant", cval=0)
    acquired = ndimage.map_coordinates(observed, coordinates, order=0, mode="constant", cval=0)
    exterior = ndimage.map_coordinates(outside, coordinates, order=0, mode="constant", cval=0)
    center = 10
    outward, inward = hu[:center + 1][::-1], hu[center:]
    air_hit = (outward[1:] < -700) & exterior[:center][::-1]
    backing = (inward[1:] > 5) & acquired[center + 1:]
    cap = backing[:-2] & backing[1:-1] & backing[2:]
    air_step, cap_step = air_hit.argmax(axis=0) + 1, cap.argmax(axis=0) + 1
    outer = np.arange(len(outward))[:, None] <= air_step
    inner = np.arange(len(inward))[:, None] <= cap_step
    through_cap = np.arange(len(inward))[:, None] <= cap_step + 2
    return (
        air_hit.any(axis=0) & cap.any(axis=0) & (air_step >= 2)
        & ((air_step + cap_step) * .5 <= 7)
        & ((native[:center + 1][::-1] < -190) & (native[:center + 1][::-1] > -600) & outer).any(axis=0)
        & (~outer | (native[:center + 1][::-1] <= -30)).all(axis=0)
        & (~outer | acquired[:center + 1][::-1]).all(axis=0)
        & (~through_cap | acquired[center:]).all(axis=0)
        & (~outer[1:] | (-np.diff(outward, axis=0) >= 1)).all(axis=0)
        & (~inner[1:] | (np.diff(inward, axis=0) >= 0)).all(axis=0)
        & (inward[1] - outward[1] >= 35)
        & (inward[0] - outward[1] > 10) & (inward[1] - inward[0] > 10)
        & ((inward >= 20) & (native[center:] >= 20) & through_cap).any(axis=0)
    )


def _exclude_coherent_skin_ramps(fat, plane, valid, spacing_yx, outside, distance, target):
    """Exclude long exterior air/dermis transitions with no local fat plateau on the normal."""
    sy, sx = spacing_yx
    # Measure continuity on the acquired HU image, including neighbours already
    # excluded by other rules. Only current fat pixels can change in the output.
    eligible = target & (distance < 7)
    if not (fat & eligible).any():
        return fat
    eligible[[0, -1], :] = False
    eligible[:, [0, -1]] = False
    y, x = np.where(eligible)
    distance = ndimage.gaussian_filter(distance, (1.1 / sy, 1.1 / sx))
    ny = (distance[y + 1, x] - distance[y - 1, x]) / (2 * sy)
    nx = (distance[y, x + 1] - distance[y, x - 1]) / (2 * sx)
    norm = np.maximum(np.hypot(ny, nx), 1e-4)
    ny, nx = ny / norm, nx / norm
    # The full interpolation stencil must contain only acquired pixels.
    observed = ndimage.binary_erosion(valid, structure=np.ones((3, 3), bool))
    image = np.asarray(plane, dtype=np.float32)
    votes = np.zeros_like(fat)
    for start in range(0, len(y), 4096):
        sl = slice(start, start + 4096)
        keep = _surface_profile_votes(image, observed, outside, y[sl], x[sl], (ny[sl], nx[sl]), spacing_yx)
        votes[y[sl][keep], x[sl][keep]] = True
    labels, count = ndimage.label(votes, structure=np.ones((3, 3), bool))
    drop = np.zeros(count + 1, dtype=bool)
    # Require at least 35 mm of connected native surface evidence. Small true
    # depots and short contacts cannot independently trigger this rule.
    for index, box in enumerate(ndimage.find_objects(labels), 1):
        span = np.asarray([s.stop - s.start - 1 for s in box]) * spacing_yx
        if np.hypot(*span) < 35:
            continue
        points = np.argwhere(labels[box] == index) * spacing_yx
        _, axes = np.linalg.eigh(np.cov(points.T))
        drop[index] = np.ptp(points @ axes[:, -1]) >= 35
    return fat & ~drop[labels]


def _exclude_exterior_ramps(fat, plane, valid, spacing_yx, *filters):
    """Apply the surface filters in order on one native exterior-air distance map."""
    if (min(plane.shape) < 15 or not fat.any()
            or min(spacing_yx) < 0.25 or max(spacing_yx) > 1.05):
        return fat
    air = valid & (plane < -650)
    exterior = air | ~valid
    seed = np.zeros_like(exterior)
    seed[[0, -1], :] = exterior[[0, -1], :]
    seed[:, [0, -1]] = exterior[:, [0, -1]]
    outside = ndimage.binary_propagation(seed, mask=exterior) & air
    if not outside.any():
        return fat
    target = valid & (plane >= -190) & (plane <= -30)
    distance = ndimage.distance_transform_edt(~outside, sampling=spacing_yx)
    for apply_filter in filters:
        fat = apply_filter(fat, plane, valid, spacing_yx, outside, distance, target)
    return fat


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


def _exclude_dense_trabecular_marrow(fat, plane, valid, spacing_yx):
    """Exclude compact spaces with a closed cortex and multiple internal mineralized foci."""
    if min(spacing_yx) < 0.25 or max(spacing_yx) > 1.05:
        return fat
    target = fat & valid & (plane >= -190) & (plane <= -30)
    if not target.any():
        return fat
    neighbors = np.ones((3, 3), dtype=bool)
    mineral = valid & (plane >= 600)
    enclosed = ndimage.binary_fill_holes(mineral, structure=neighbors) & ~mineral
    candidates = enclosed & target
    if not candidates.any():
        return fat

    labels, _ = ndimage.label(enclosed)
    boxes = ndimage.find_objects(labels)
    result = fat.copy()
    pixel_area = float(np.prod(spacing_yx))
    for index in np.unique(labels[candidates]):
        box = boxes[index - 1]
        space = labels[box] == index
        inside = ndimage.binary_fill_holes(space, structure=neighbors)
        if not valid[box][inside].all():
            continue
        depth = ndimage.distance_transform_edt(np.pad(inside, 1), sampling=spacing_yx)[1:-1, 1:-1]
        if depth.max() > 5:
            continue
        core = inside & (depth >= 1.5)
        # Dense islands fully separated from the enclosing wall support marrow.
        if np.count_nonzero(core & mineral[box]) * pixel_area < 0.5:
            continue
        # Identify complete foci before measuring deep area. Two lobes joined near
        # the wall still form a single focus.
        foci, count = ndimage.label(inside & (plane[box] >= 450), structure=neighbors)
        areas = np.bincount(foci[core], minlength=count + 1)[1:] * pixel_area
        if np.count_nonzero(areas >= 1) >= 2:
            result[box] &= ~(space & target[box])
    return result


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
    standard_range = (lower, upper) == (-190, -30)
    mask = np.zeros(source.volume.shape, dtype=np.uint8)
    spacing_yx = np.linalg.norm(source.affine[:3, [1, 0]], axis=0)
    suspected_supports = {}
    stack_air_test = None
    if soft_tissue_only and standard_range and len(mask) > 1:
        stack_air_test = _stack_component_test(source, air=True)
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
                fat = _exclude_internal_gas_rims(fat, plane, valid, spacing_yx)
                if standard_range:
                    fat = _exclude_dense_trabecular_marrow(fat, plane, valid, spacing_yx)
                    fat = _exclude_small_gas_pockets(fat, plane, valid, spacing_yx, stack_air_test, z)
                fat = _exclude_exterior_ramps(
                    fat, plane, valid, spacing_yx, _exclude_native_ray_ramps, _exclude_coherent_skin_ramps
                )
            if soft_tissue_only and standard_range:
                filtered = _exclude_bracketed_support(fat, plane, valid, spacing_yx, tissue)
                if len(mask) == 1:
                    fat = filtered
                elif filtered is not fat:
                    removed = np.flatnonzero(fat & ~filtered)
                    if removed.size:
                        suspected_supports[z] = removed
            mask[z] = fat
    if suspected_supports:
        detached_support = _stack_component_test(source, air=False)
        for z, pixels in suspected_supports.items():
            mask[z].ravel()[pixels[detached_support(z, pixels)]] = 0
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
