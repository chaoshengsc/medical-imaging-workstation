"""Native CT terminal branches of a previously bound renal segmentation."""

import numpy as np
from scipy import ndimage as ndi


def _summit(mask, syx):
    yy, xx = np.nonzero(mask)
    if not len(yy):
        return None
    roi = np.s_[yy.min() : yy.max() + 1, xx.min() : xx.max() + 1]
    d = ndi.distance_transform_edt(np.pad(mask[roi], 1), sampling=syx)[1:-1, 1:-1]
    peak = d.max()
    near = d >= 0.96 * peak
    cc, _ = ndi.label(near)
    win = cc[np.unravel_index(np.argmax(d), d.shape)]
    center = np.asarray(ndi.center_of_mass(cc == win)) + [yy.min(), xx.min()]
    return center, float(peak)


def _anchor(labels, prior, z, end, d, spacing):
    sx, sy, sz = spacing
    syx = (sy, sx)
    history = list(range(end - d, -1 if d > 0 else len(labels), -d))
    history = history[: max(4, min(80, int(70 / sz)))]
    records = []
    for k in history:
        s = _summit(labels[k] == prior, syx)
        if s is not None:
            records.append((k, *s))
    current = _summit(labels[end] == prior, syx)
    if not records:
        return
    if current is None:
        if abs(records[0][0] - end) * sz > max(7, 2 * sz):
            return
        current = records[0][1:]
    choices = []
    for i in range(len(records) - 2):
        cluster = records[i : i + 3]
        if abs(cluster[0][0] - cluster[-1][0]) != 2:
            continue
        centers = np.array([u[1] for u in cluster])
        radius = float(np.median([u[2] for u in cluster]))
        c = np.median(centers, axis=0)
        jitter = np.linalg.norm((centers - c) * syx, axis=1).max()
        shift = np.linalg.norm((current[0] - c) * syx)
        if (
            radius < 9
            or current[1] > 0.64 * radius
            or jitter > max(3, 0.25 * radius)
            or shift < max(7, 0.57 * radius)
            or abs(cluster[0][0] - end) * sz < 10
        ):
            continue
        choices.append(
            (
                radius - 0.4 * jitter - 0.035 * abs(cluster[0][0] - end) * sz,
                cluster[1][0],
                c,
                radius,
                shift,
            )
        )
    if choices:
        return max(choices, key=lambda a: a[0])[1:]


def _changing_region(volume, labels, zpair, center, radius, prior, spacing, seedmask, pivot=None):
    """Locate one compact *area* of consistent native CT evolution over a terminal slab."""
    sx, sy, sz = spacing
    syx = np.array((sy, sx))
    dy, dx = np.ceil((radius + 7) / syx).astype(int)
    sy0 = max(0, int(center[0]) - dy)
    sy1 = min(volume.shape[1], int(center[0]) + dy + 2)
    sx0 = max(0, int(center[1]) - dx)
    sx1 = min(volume.shape[2], int(center[1]) + dx + 2)
    box = np.s_[sy0:sy1, sx0:sx1]
    yy, xx = np.mgrid[sy0:sy1, sx0:sx1]
    radial = np.hypot((yy - center[0]) * sy, (xx - center[1]) * sx)
    raw = np.array([volume[k][box] for k in zpair], dtype=np.float32)
    names = np.array([labels[k][box] for k in zpair])

    def smooth(v, scale):
        return ndi.gaussian_filter(v, np.divide(scale, syx))

    signal = np.array([smooth(v, 1.2) for v in raw])
    sigma = np.array(
        [np.sqrt(np.maximum(0, smooth(v * v, 2.0) - smooth(v, 2.0) ** 2)) for v in raw]
    )
    anchor = seedmask[box] != 0
    interior = ndi.distance_transform_edt(anchor, sampling=syx) > 1.3
    central = (radial <= 0.62 * radius) & interior
    if central.sum() < 12:
        return (), {}
    earlier = (
        smooth(np.asarray(volume[pivot][box], np.float32), 1.2) if pivot is not None else signal[0]
    )
    tissue_floor = max(-12.0, min(42.0, float(np.quantile(earlier[central], 0.16)) - 43.0))
    other = (names != 0) & (names != prior) & (names != (24 if prior == 2 else 23))
    opposite = np.isin(names, (3, 23) if prior == 2 else (2, 24))
    clear = np.all((signal[:3] > tissue_floor - 9) & (signal[:3] < 215) & (sigma[:3] < 56), axis=0)
    broader = (radial < 0.98 * radius) & interior & clear & ~np.any(opposite[:3], axis=0)
    ring = (radial >= 0.64 * radius) & (radial <= 1.06 * radius) & clear
    if ring.sum() < 18:
        return (), {}
    d1 = signal[1] - signal[0]
    d2 = signal[2] - signal[1]
    noise = float(np.median(sigma[0][central]))
    threshold = float(np.clip(1.25 * noise, 19, 29))
    # Apply a physical aperture around the preceding large, stable lobe.
    # Normal-organ displacement is intentionally not used as a distal center.
    candidates = []
    for sign in (-1, 1):
        # Native HU changes set the high threshold. A broad reference annulus
        # only corrects a global phase/scan-level shift.
        off = float(np.clip(np.median((d1 + d2)[ring]), -8, 8))
        span = sign * (d1 + d2 - off)
        strong = (span >= threshold) & broader
        weak = (span >= 0.85 * threshold) & broader
        labels_cc, n = ndi.label(weak)
        for q in range(1, n + 1):
            cc = labels_cc == q
            support = cc & strong & (radial < 0.57 * radius)
            if support.sum() * sx * sy < max(10.0, 0.014 * np.pi * radius**2):
                continue
            # Score the extent of supported tissue, not its highest-changing pixel.
            weight = np.exp(-0.5 * (radial / (0.36 * radius)) ** 2)
            score = float(np.sum(weight[support]) * sx * sy)
            if score > 0:
                candidates.append((score, sign, cc, span))
    if not candidates:
        return (), {}
    best, sign, cc, span = max(candidates, key=lambda item: item[0])
    masks = []
    gains = []
    native = []
    diag = {
        "regional_score": round(best, 2),
        "threshold_hu": round(threshold, 1),
        "polarity": int(sign),
        "tissue_floor": round(tissue_floor, 2),
        "components": [],
    }
    for j, aperture in enumerate((0.59, 0.51)):
        tissue = (signal[j] >= tissue_floor) & (signal[j] < 195) & (sigma[j] < 49) & ~opposite[j]
        part = cc & (radial <= aperture * radius) & tissue
        # Closing is restricted to nearby eligible renal-range tissue.
        foot = np.hypot(*np.mgrid[-4:5, -4:5] * syx[:, None, None]) <= 1.7
        part = (
            ndi.binary_fill_holes(ndi.binary_closing(part, structure=foot))
            & tissue
            & (radial <= aperture * radius)
        )
        comp, n = ndi.label(part)
        if not n:
            return (), diag
        sizes = np.bincount(comp.ravel())
        sizes[0] = 0
        part = comp == sizes.argmax()
        if j:
            part &= ndi.distance_transform_edt(~masks[0], sampling=syx) <= 2.3
        area = part.sum() * sx * sy
        if area < max(8.0, 0.007 * np.pi * radius**2):
            return (), diag
        conflict = np.count_nonzero(part & other[j]) / max(1, part.sum())
        if conflict > 0.62:
            return (), diag
        if conflict > 0.34:
            unclaimed = part & ~other[j]
            surround = ndi.distance_transform_edt(~part, sampling=syx)
            exterior = other[j] & (surround > 0) & (surround < 5) & clear
            if unclaimed.sum() >= 8 and exterior.sum() >= 12:
                tissue_mu = float(np.median(signal[j][unclaimed]))
                outside_mu = float(np.median(signal[j][exterior]))
                scale = max(7.0, 0.6 * float(np.median(sigma[j][unclaimed])))
                if abs(tissue_mu - outside_mu) > scale:
                    # Reassignment requires image evidence for the neighboring
                    # tissue as well as its non-renal model label. Preserve
                    # a native partial-volume band around the unclaimed core.
                    band = ndi.distance_transform_edt(~unclaimed, sampling=syx)
                    wins = np.abs(signal[j] - outside_mu) + 0.35 * scale < np.abs(
                        signal[j] - tissue_mu
                    )
                    part &= ~(other[j] & wins & (band > 1.1))
                    area = part.sum() * sx * sy
                    conflict = np.count_nonzero(part & other[j]) / max(1, part.sum())
        outer = ndi.distance_transform_edt(~part, sampling=syx)
        surround = (outer >= 1.8) & (outer <= 6.2) & clear
        if surround.sum() < 12:
            return (), diag
        g1 = float(sign * (np.median(d1[part]) - np.median(d1[surround])))
        g2 = float(sign * (np.median(d2[part]) - np.median(d2[surround])))
        local_span = float(np.median(span[part]))
        diag["components"].append(
            {
                "area_mm2": round(area, 2),
                "center_yx": np.mean([yy[part], xx[part]], axis=1).round(2).tolist(),
                "other": round(float(conflict), 3),
                "gains": [round(g1, 1), round(g2, 1)],
                "span": round(local_span, 1),
            }
        )
        if min(g1, g2) < -4 or g1 + g2 < 11:
            return (), diag
        gains.append((g1, g2, local_span))
        masks.append(part)
        native_mask = np.zeros(volume.shape[1:], bool)
        native_mask[box] = part
        native.append(native_mask)
    # A continuing vessel or elongated non-renal object can give a strong
    # change at two adjacent sections. Check whether its response actually
    # terminates here on the subsequent independent pair.
    remaining = None
    if len(zpair) >= 4:
        later = sign * (
            signal[3] - signal[1] - np.clip(np.median((signal[3] - signal[1])[ring]), -8, 8)
        )
        remaining = float(np.mean(later[masks[1]] >= 0.85 * threshold))
    diag["continuing_fraction"] = None if remaining is None else round(remaining, 3)
    diag["strong"] = (
        remaining is not None
        and remaining < 0.43
        and best >= 22
        and min(x[0] for x in gains) >= 4
        and min(x[1] for x in gains) >= 4
        and min(x[2] for x in gains) >= threshold + 3
    )
    return native, diag


def _proximal_tissue_margin(
    volume, labels, k, phase_step, center, radius, syx, first, second, prior
):
    """Recover a connected proximal tissue rim on the advancing face of the branch.

    A peripheral voxel needs a similar tissue time-course on two immediately
    preceding acquired sections, in a nearby interior part of the same lobe.
    The opposite organ, mislabeled edges and isotropic ring expansion are excluded.
    """
    sample = np.nonzero(first)
    if not len(sample[0]) or second.sum() > 0.99 * first.sum():
        return first, {}
    centroid = np.array([np.mean(axis) for axis in sample])
    motion = (centroid - center) * syx
    travelled = np.linalg.norm(motion)
    if travelled < max(3.0, 0.12 * radius):
        return first, {}
    axis = motion / travelled
    sy, sx = syx
    sl = tuple(
        slice(
            max(0, int(points.min() - np.ceil(6 / d))),
            min(first.shape[i], int(points.max() + np.ceil(6 / d) + 1)),
        )
        for i, (points, d) in enumerate(zip(sample, syx, strict=True))
    )
    m = first[sl]
    m2 = second[sl]
    yy, xx = np.mgrid[sl[0], sl[1]]
    dy = (yy - centroid[0]) * sy
    dx = (xx - centroid[1]) * sx
    proj = axis[0] * dy + axis[1] * dx
    cross = np.abs(axis[1] * dy - axis[0] * dx)
    radius_here = np.sqrt(first.sum() * sx * sy / np.pi)
    dist = ndi.distance_transform_edt(~m, sampling=syx)
    rind = (dist > 0) & (dist <= min(3.4, 0.55 * radius_here)) & (proj > 0) & (proj > 1.15 * cross)
    # The source-side tissue must persist under a small range of corresponding
    # positions; tolerate native sampling and gradual movement of the lobe.
    planes = [np.asarray(volume[k - i * phase_step][sl], np.float32) for i in (0, 1, 2)]
    means = [ndi.gaussian_filter(p, 1.2 / syx) for p in planes]
    spread = np.sqrt(
        np.maximum(
            0,
            ndi.gaussian_filter(planes[0] ** 2, 2 / syx)
            - ndi.gaussian_filter(planes[0], 2 / syx) ** 2,
        )
    )
    near_inside = m & (proj >= 0) & (cross <= max(2.0, 0.8 * radius_here)) & ~m2
    if near_inside.sum() < 10:
        near_inside = m & (proj >= 0)
    if near_inside.sum() < 8:
        return first, {}
    refs = np.array([np.median(d[near_inside]) for d in means])
    # Match the preceding tissue, while allowing the same final-section phase
    # change that occurs inside its own near-boundary neighbors.
    curr = means[0]
    prox = (means[1] + means[2]) * 0.5
    prior_ct = 0.5 * (refs[1] + refs[2])
    compatible = (np.abs(prox - prior_ct) < 23) & (np.abs(means[1] - means[2]) < 33)
    compatible &= (curr > prior_ct - 16) & (curr < prior_ct + 34) & (np.abs(curr - prox) < 32)
    compatible &= (spread < 45) & (curr > 5)
    named = labels[k][sl]
    opp = (3, 23) if prior == 2 else (2, 24)
    compatible &= ~np.isin(named, opp)
    # An independently identified competing organ blocks extrapolation into
    # its interior, while the original proposal retains ambiguous boundary voxels.
    compatible &= np.isin(named, (0, prior, 24 if prior == 2 else 23))
    add = ndi.binary_propagation(m, mask=m | (rind & compatible)) & ~m
    area = add.sum() * sx * sy
    if area < 2 or add.sum() > 0.30 * first.sum():
        return first, {}
    # Similar HU within the inner wedge is insufficient if the entire
    # surrounding tissue looks identical. Require a measurable profile
    # difference across the proposed new border on at least one native plane.
    outside_distance = ndi.distance_transform_edt(~add, sampling=syx)
    outside = (~m & ~add & (outside_distance > 0.65) & (outside_distance <= 3)
               & (proj > 0) & (cross < 1.2 * radius_here))
    if outside.sum() < 6:
        return first, {}
    quantiles = (0.25, 0.50, 0.75)
    differences = [
        np.max(np.abs(np.quantile(image[add], quantiles) - np.quantile(image[outside], quantiles)))
        for image in means
    ]
    if max(differences) < 4:
        return first, {}
    out = first.copy()
    out[sl] |= add
    return out, {"extra_mm2": round(float(area), 2), "motion_mm": round(float(travelled), 2)}


def discover_renal_branch_planes(
    volume,
    working,
    fused,
    labels,
    seed_z,
    affine,
    kidney,
    reviews,
    *,
    occupied_optional=(),
    progress=None,
):
    """Return sparse default and review-only planes for a departing renal branch.

    The existing fusion has already verified the source, patient, selected
    side and original manual seed. Its model/local disagreements supply the
    directional endpoints to inspect. All layer numbers are native, zero-based.
    """
    spacing = tuple(float(v) for v in np.linalg.norm(np.asarray(affine)[:3, :3], axis=0))
    defaults = []
    optional = []
    diagnostics = []
    reserved = set(int(k) for k in occupied_optional)
    occupied = working.any(axis=(1, 2))
    for review in reviews:
        direction = review["direction"]
        end = review["last_accepted_z0"]
        if progress:
            progress(len(working) - 1)
        if (end - seed_z) * direction < 1:
            continue
        anchor = _anchor(labels, kidney, seed_z, end, direction, spacing)
        if anchor is None:
            continue
        pivot, center, radius, shift = anchor
        if (end - pivot) * direction <= 0 or abs(seed_z - pivot) * spacing[2] > 95:
            continue
        if not np.any((fused[pivot] != 0) & (labels[pivot] == kidney)):
            continue
        between = range(pivot, end + direction, direction)
        if any(occupied[k] and k != pivot and k != seed_z for k in between):
            continue
        order = []
        for step in (1, 2, 3, 4):
            k = end + direction * step
            if not 0 <= k < len(working) or occupied[k]:
                break
            order.append(k)
        if len(order) < 3 or any(k in reserved or fused[k].any() for k in order[:2]):
            continue
        masks, temporal = _changing_region(
            volume, labels, order, center, radius, kidney, spacing, fused[pivot] != 0, pivot
        )
        diagnostics.append(
            {
                "pivot_z0": int(pivot),
                "model_shift_mm": float(shift),
                "anchor_yx": center.tolist(),
                "radius_mm": float(radius),
                "localized_change": temporal,
            }
        )
        if len(masks) != 2:
            continue
        if temporal.get("strong"):
            masks[0], margin = _proximal_tissue_margin(
                volume,
                labels,
                order[0],
                direction,
                center,
                radius,
                np.array((spacing[1], spacing[0])),
                masks[0],
                masks[1],
                kidney,
            )
            if margin:
                temporal["proximal_margin"] = margin
        destination = defaults if temporal.get("strong") else optional
        for k, m in zip(order[:2], masks, strict=True):
            if not m.any():
                continue
            plane = m.astype(np.uint8) * working[seed_z].max()
            destination.append((int(k), plane))
            reserved.add(int(k))
    return tuple(defaults), tuple(optional), tuple(diagnostics)
