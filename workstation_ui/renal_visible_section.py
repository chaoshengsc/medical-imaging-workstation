"""Recover compact acquired sections which a fast-tapering renal contour partially covers."""
import numpy as np
from scipy import ndimage as ndi


def _supported_section(frame, before, distal, mask, previous, local, organ_labels, same, spacing):
    if mask.sum() < 12 or previous.sum() < 1.2 * mask.sum():
        return None
    # An exterior fat border must be observable within the native crop. A bright
    # component reaching the crop boundary could be continuous with another organ.
    yy, xx = np.where(mask | previous)
    margin = np.ceil(20 / spacing).astype(int)
    box = tuple(slice(max(0, int(v.min()) - int(pad)), min(size, int(v.max()) + int(pad) + 1))
                for v, pad, size in zip((yy, xx), margin, mask.shape, strict=True))
    roi = mask[box]
    proximal = previous[box]
    core = ndi.binary_erosion(roi)
    if core.sum() < 3:
        return None
    image = ndi.gaussian_filter(np.asarray(frame[box], np.float32), 0.9 / spacing)
    prior_image = ndi.gaussian_filter(np.asarray(before[box], np.float32), 0.9 / spacing)
    fg = float(np.median(image[core]))
    if not 15 <= fg <= 195 or not np.isfinite(image).all() or not np.isfinite(prior_image).all():
        return None
    fat = image < -38
    if not fat.any():
        return None
    near_fat = ndi.distance_transform_edt(~fat, sampling=spacing) < 4
    proximal_distance = ndi.distance_transform_edt(~proximal, sampling=spacing)
    contour_distance = ndi.distance_transform_edt(~roi, sampling=spacing)
    foreign = (organ_labels[box] != 0) & ~np.isin(organ_labels[box], same)
    suggestion = local[box] != 0
    area = float(np.prod(spacing))
    total = int(roi.sum())
    preceding_area = int(proximal.sum())
    # A compact neighboring vessel can be indistinguishable on a single acquired section.
    # Do not admit an added region with matching HU persisting beyond the tracked pole.
    distal_images = [ndi.gaussian_filter(np.asarray(v[box], np.float32), 0.9 / spacing) for v in distal]
    if any(not np.isfinite(d).all() for d in distal_images):
        return None
    persistent = np.logical_and.reduce([(d > 15) & (np.abs(d - image) < 16) for d in distal_images])
    best = None
    for threshold in np.unique(np.clip(fg * np.array([0.15, 0.32, 0.50, 0.70]), 5, 75)):
        labels, count = ndi.label(image > threshold)
        hits = np.bincount(labels[roi], minlength=count+1)
        hits[0] = 0
        if not hits.any():
            continue
        index = int(hits.argmax())
        region = labels == index
        pixels = int(region.sum())
        overlap = hits[index] / total
        if (region[0].any() or region[-1].any() or region[:, 0].any() or region[:, -1].any()
                or overlap < 0.5 or pixels > min(1.12 * preceding_area, 10 * total)):
            continue
        supported = np.mean(proximal_distance[region] <= 1.3)
        if (supported < 0.84 or np.percentile(contour_distance[region], 97) > 16
                or foreign[region].mean() > 0.14 or np.mean(prior_image[region] > 5) < 0.70):
            continue
        perimeter = region & ~ndi.binary_erosion(region)
        fat_facing = float(near_fat[perimeter].mean())
        if fat_facing < 0.32:
            continue
        extra = region & ~roi & ~foreign & (proximal_distance <= 2.2) & (np.abs(image-prior_image) < 72)
        n = int(extra.sum())
        if n * area < 10 or n < 0.08 * total:
            continue
        sharp_taper = (preceding_area > 5 * total and pixels > 1.4 * total
                       and overlap > 0.8 and supported > 0.88 and fat_facing > 0.35)
        # A bright cap can be absent from local tracking. Accept the observed core
        # only if it is tightly contained in the preceding ipsilateral tissue,
        # sharply fat-bounded, and actually fades on both acquired distal frames.
        lower_distal = np.minimum(image - distal_images[0], image - distal_images[1])
        fading_core = (threshold >= max(18, 0.30 * fg) and 1.12 * total <= pixels <= 3 * total
                       and overlap > 0.78 and supported > 0.92 and fat_facing > 0.70
                       and np.percentile(contour_distance[region], 95) <= 4.5
                       and np.median(lower_distal[extra]) > 29
                       and np.mean(lower_distal[extra] > 14) > 0.50)
        if not (sharp_taper or fading_core or suggestion[extra].mean() > 0.3):
            continue
        # Fill only continuous tissue from the admitted boundary without crossing competing organs.
        extra = ndi.binary_propagation(roi, mask=roi | extra) & ~roi
        pieces, pc = ndi.label(extra, structure=np.ones((3, 3), bool))
        sizes = np.bincount(pieces.ravel(), minlength=pc + 1)
        steady = np.bincount(pieces[persistent], minlength=pc + 1)
        keep = (sizes * area >= 4) & (steady < 0.55 * sizes)
        keep[0] = False
        extra = keep[pieces]
        if extra.sum() * area >= 10 and (best is None or extra.sum() > best.sum()):
            best = extra
    if best is None:
        return None
    output = mask.copy()
    output[box] |= best
    return output


def resolved_superior_sections(volume, working, fused, local, labels, seed, affine, kidney, reserved=()):
    """Propose in-plane corrections only on the last three contiguous automatic superior slices."""
    spacing = np.linalg.norm(affine[:3, :3], axis=0)
    direction = 1 if affine[2, 2] > 0 else -1
    occupied = working.any(axis=(1, 2))
    has_result = fused.any(axis=(1, 2))
    k = seed + direction
    order = []
    while 0 <= k < len(fused) and has_result[k] and not occupied[k]:
        order.append(k)
        k += direction
    # A user-authored slice further out can make an artificial endpoint.
    if not order or (0 <= k < len(fused) and occupied[k]):
        return ()
    second_beyond = k + direction
    if not (0 <= second_beyond < len(fused)) or occupied[second_beyond] or has_result[second_beyond]:
        return ()
    distal = (volume[k], volume[second_beyond])
    reserved = set(reserved)
    proposals = []
    same = (kidney, 24 if kidney == 2 else 23)
    for k in order[-3:]:
        previous = k - direction
        if k in reserved or previous in reserved:
            continue
        mask = fused[k] != 0
        revised = _supported_section(volume[k], volume[previous], distal, mask, fused[previous] != 0,
                                     local[k], labels[k], same, spacing[[1, 0]])
        if revised is not None:
            plane = fused[k].copy()
            plane[revised & ~mask] = fused[seed].max()
            proposals.append((k, plane))
    return tuple(proposals)
