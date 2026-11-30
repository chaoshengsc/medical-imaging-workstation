"""CT-supported renal boundary and endpoint refinement on source slices."""

import numpy as np
from scipy import ndimage as ndi

from workstation_ui.renal_terminal_branch import discover_renal_branch_planes
from workstation_ui.renal_tracking import (
    _base_fuse_renal_arrays,
    _ct_spacing,
    _signed_distance_mm,
    _touches_edge,
)


def _native_edge(image, mask, syx, reference=None):
    # Native, physical-scale edges. Small terminal cross-sections need not
    # contain twelve resampled pixels to provide a measurable boundary.
    y, x = np.nonzero(mask)
    if len(y) < 3:
        return (0.0, 0)
    py, px = np.ceil(7 / np.asarray(syx)).astype(int)
    box = (
        slice(max(0, y.min() - py), min(mask.shape[0], y.max() + py + 1)),
        slice(max(0, x.min() - px), min(mask.shape[1], x.max() + px + 1)),
    )
    m = mask[box]
    im = np.asarray(image[box], np.float32)
    if not np.isfinite(im).all():
        return (0.0, 0)
    sd = ndi.distance_transform_edt(m, sampling=syx) - ndi.distance_transform_edt(~m, sampling=syx)
    fy, fx = np.gradient(ndi.gaussian_filter(sd, np.asarray((0.8, 0.8)) / syx), *syx)
    edge = m & ~ndi.binary_erosion(m)
    ey, ex = np.nonzero(edge)
    norm = np.hypot(fy[ey, ex], fx[ey, ex])
    valid = (
        (norm > 0.1)
        & (ey >= 2 / syx[0])
        & (ex >= 2 / syx[1])
        & (ey < im.shape[0] - 2 / syx[0])
        & (ex < im.shape[1] - 2 / syx[1])
    )
    if reference is not None:
        ref = reference[box]
        if ref.any():
            rsd = ndi.distance_transform_edt(~ref, sampling=syx) - ndi.distance_transform_edt(
                ref, sampling=syx
            )
            valid &= np.abs(rsd[ey, ex]) > 2.0
    if valid.sum() < 3:
        return (0.0, 0)
    ey, ex = ey[valid], ex[valid]
    ny = fy[ey, ex] / norm[valid] / syx[0]
    nx = fx[ey, ex] / norm[valid] / syx[1]
    smooth = ndi.gaussian_filter(im, np.asarray((0.75, 0.75)) / syx)

    def sample(dist):
        return ndi.map_coordinates(
            smooth, [ey + ny * dist, ex + nx * dist], order=1, mode="nearest"
        )

    near = sample(1.3) - sample(-1.6)
    far = sample(2.0) - sample(-3.4)
    supported = (np.abs(near) >= 13.0) & (np.abs(far) >= 19.0) & (near * far > 0)
    return float(supported.mean()), int(len(near))


def _restore_local_boundaries(
    volume, working, local, result, z, labels, kidney, limits, spacing, progress
):
    sx, sy, sz = spacing
    syx = np.asarray((sy, sx))
    first, last = limits
    other = (3, 23) if kidney == 2 else (2, 24)
    same = (kidney, 24 if kidney == 2 else 23)
    local_area = np.count_nonzero(local, axis=(1, 2))
    occupied = np.any(working, axis=(1, 2))
    seed = working[z] != 0
    seed_organ = np.isin(labels[z], same)
    seed_dice = 2 * np.count_nonzero(seed & seed_organ) / max(1, seed.sum() + seed_organ.sum())
    seed_extra = np.count_nonzero(seed & (_signed_distance_mm(seed_organ, syx) > 3))
    manual_confirms_model = seed_dice >= 0.92 and seed_extra < max(5, 0.01 * seed.sum())
    tag = working[z].max()
    restored = []
    for d in (-1, 1):
        prev = local[z] != 0
        peak = local_area[z]
        continuous = True
        proposals = []
        pole = first if d < 0 else last
        outward = np.arange(pole + d, len(local_area) if d > 0 else -1, d)
        occupied_or_empty = np.flatnonzero(occupied[outward] | (local_area[outward] == 0))
        if len(occupied_or_empty):
            outward = outward[: occupied_or_empty[0]]
        # Before trusting a local continuation beyond the anatomical model,
        # check whether the *full* extra run tends toward a smaller pole.
        # A small cylinder in a nearby vessel can have a perfectly clear rim.
        credible_tip = True
        if len(outward) * sz >= 6.0 and len(outward) >= 3:
            third = max(1, len(outward) // 3)
            near_area = np.median(local_area[outward[:third]])
            end_area = np.median(local_area[outward[-third:]])
            credible_tip = end_area <= 0.68 * near_area
        for k in range(z + d, len(working) if d > 0 else -1, d):
            if occupied[k] or not local_area[k]:
                break
            if progress and k % 8 == 0:
                progress(len(working) - 1)
            m = local[k] != 0
            f = result[k] != 0
            peak = max(peak, local_area[k])
            common = np.count_nonzero(m & prev)
            if common < 0.40 * min(local_area[k], prev.sum()):
                continuous = False
            prev = m
            lost = m & ~f
            if not continuous or lost.sum() * sx * sy < max(8.0, 0.075 * local_area[k] * sx * sy):
                continue
            if (lost & np.isin(labels[k], other)).any():
                continue
            # An alternative graph-cut may follow a real *other* organ border.
            # Extensions farther than the model need continuity, taper and
            # agreement that the lost tissue is not assigned another organ.
            named = ~np.isin(labels[k], (0, *same))
            if np.count_nonzero(lost & named) > 0.35 * lost.sum():
                continue
            outside = k < first or k > last
            if outside:
                if not credible_tip:
                    continue
                if local_area[k] > 0.64 * peak and abs(k - pole) * sz > min(3.0, sz + 1.0):
                    continue
                prior_k = int(np.clip(k - d * max(1, round(8 / sz)), 0, len(working) - 1))
                if (
                    (prior_k - z) * d >= 0
                    and local_area[prior_k]
                    and local_area[k] > 1.18 * local_area[prior_k]
                ):
                    continue
            elif f.any() and np.count_nonzero(f & m) < 0.30 * min(f.sum(), m.sum()):
                continue
            global_quality, n = _native_edge(volume[k], m, syx)
            if n < 7 or global_quality < 0.64:
                continue
            # Only compare measured boundaries in the parts that actually
            # differ. Identical high-quality portions must not mask a cut
            # through solid renal tissue elsewhere on the slice.
            local_quality, nlocal = _native_edge(volume[k], m, syx, f)
            fused_quality, nfused = _native_edge(volume[k], f, syx, m) if f.any() else (0.0, 0)
            demonstrated = (
                nlocal >= 5
                and local_quality >= 0.74
                and (nfused < 4 or local_quality - fused_quality >= 0.14)
            )
            if outside and global_quality >= 0.78:
                demonstrated = True
            if demonstrated:
                proposals.append((int(k), outside, float(lost.sum() / max(1, local_area[k]))))
        # An isolated outward rim in a single transverse slice is easy to
        # mistake for renal tissue. Prefer sustained, substantial divergence.
        groups = []
        for item in proposals:
            if not groups or abs(item[0] - groups[-1][-1][0]) > 1:
                groups.append([])
            groups[-1].append(item)
        for group in groups:
            has_capsule_run = (
                len(group) >= 2
                and len(group) * sz >= 4
                and np.median([item[2] for item in group]) >= 0.17
            )
            for k, outside, fraction in group:  # noqa: B007
                if not outside and (not has_capsule_run or manual_confirms_model):
                    continue
                result[k][local[k] != 0] = tag
                restored.append(k)
    return restored


def _compact_cap_candidate(
    frame, before, prior, spacing, origin, expected, sz, organ, same, opposite, recent_marker
):
    """Search a shrinking renal cross section in native CT after contrast reversal.

    The tiny residual renal label, when present, proposes a center. Every
    outline must still have its own native-image boundary. Other anatomical
    labels supply a penalty; a hard exclusion would discard a partly-volume
    averaged renal pole labeled liver or adrenal.
    """
    spacing = np.asarray(spacing)
    area_px = int(prior.sum())
    area_mm = area_px * np.prod(spacing)
    if area_mm < 9:
        return None
    req_area = max(4.0, min(18.0, 0.025 * area_mm))
    radius = np.sqrt(area_mm / np.pi)
    im = ndi.gaussian_filter(frame, 0.7 / spacing)
    prev_sd = _signed_distance_mm(prior, spacing)
    allowed = prev_sd < min(4.0, max(1.4, 0.6 * sz))
    yy, xx = np.indices(prior.shape)
    coordinates = np.array([yy.ravel(), xx.ravel()]).T * spacing
    expected = expected - origin * spacing
    old_center = np.array(ndi.center_of_mass(prior)) * spacing
    search_distance = np.linalg.norm(coordinates - old_center, axis=1).reshape(prior.shape)
    search = allowed & (search_distance <= max(5.0, min(11.0, 0.63 * radius + 0.9 * sz)))
    renal = np.isin(organ, same) & allowed
    forbidden = np.isin(organ, opposite)
    other = (organ != 0) & ~renal & ~forbidden
    search &= ~forbidden
    if not search.any():
        return None
    prior_values = before[prior]
    low = max(-25.0, float(np.quantile(prior_values, 0.15)) - 90)
    high = min(280.0, float(np.quantile(prior_values, 0.85)) + 75)
    # Residual model islands and independent multi-scale tissue centers.
    centers = [expected, old_center]
    micro = (
        5 <= renal.sum() <= 0.28 * area_px and np.count_nonzero(renal & prior) >= 0.40 * renal.sum()
    )
    if not micro and not recent_marker:
        return None
    if micro:
        marker_center = np.array(ndi.center_of_mass(renal)) * spacing
        centers.insert(0, marker_center)
        # A residual model island can be on the edge of the partial-volume
        # pole. Search around it as well as at it, in physical coordinates.
        for angle in np.arange(8) * np.pi / 4:
            ray = np.array([np.sin(angle), np.cos(angle)])
            centers.append(marker_center + ray * max(2.0, 0.43 * radius))
    else:
        for angle in np.arange(8) * np.pi / 4:
            ray = np.array([np.sin(angle), np.cos(angle)])
            centers.append(expected + ray * max(1.5, 0.35 * radius))
    tissue = search & (im > low) & (im < high)
    for small_radius in (max(1.8, 0.27 * radius), max(2.5, 0.48 * radius)):
        center_im = ndi.gaussian_filter(frame, np.maximum(0.5, 0.40 * small_radius / spacing))
        background = ndi.gaussian_filter(frame, np.maximum(1.0, small_radius / spacing))
        contrast = np.abs(center_im - background)
        if not tissue.any():
            continue
        score = np.where(tissue, contrast - 0.65 * search_distance, -np.inf)
        for _ in range(3):
            index = np.unravel_index(np.argmax(score), score.shape)
            if not np.isfinite(score[index]):
                break
            c = np.array(index) * spacing
            centers.append(c)
            score[
                ((yy - index[0]) * spacing[0]) ** 2 + ((xx - index[1]) * spacing[1]) ** 2
                < max(2.0, 0.4 * radius) ** 2
            ] = -np.inf
    n = 36
    ang = np.arange(n) * (2 * np.pi / n)
    unit = np.array([np.sin(ang), np.cos(ang)])
    step = max(0.55, min(spacing))
    radii = np.arange(0, max(4.5, 1.5 * radius + 3.0), step)
    if len(radii) < 9:
        return None
    candidates = []
    weak = []
    for center in centers:
        cidx = np.rint(center / spacing).astype(int)
        if np.any(cidx < 0) or np.any(cidx >= prior.shape) or not tissue[tuple(cidx)]:
            continue
        coords = (center[:, None, None] + unit[:, :, None] * radii[None, None, :]) / spacing[
            :, None, None
        ]
        samples = ndi.map_coordinates(im, coords, order=1, mode="nearest")  # noqa: F841
        near = ndi.map_coordinates(
            im,
            (center[:, None, None] + unit[:, :, None] * (radii[None, None, :] - 0.95))
            / spacing[:, None, None],
            order=1,
            mode="nearest",
        )
        far = ndi.map_coordinates(
            im,
            (center[:, None, None] + unit[:, :, None] * (radii[None, None, :] + 1.65))
            / spacing[:, None, None],
            order=1,
            mode="nearest",
        )
        grad = np.abs(near - far)
        for ratio in (0.30, 0.47, 0.67, 0.82):
            target = max(1.45, radius * ratio)
            possible = np.flatnonzero(
                (radii >= max(1.05, 0.53 * target)) & (radii <= 1.55 * target)
            )
            if len(possible) < 2:
                continue
            prior_cost = 8 * (np.abs(radii[possible] - target) / max(1.8, target)) ** 1.5
            unary = np.minimum(grad[:, possible], 50.0) - prior_cost
            # Neighbor-angle smoothness discourages jumps to unrelated organ edges.
            dr = np.abs(radii[possible, None] - radii[None, possible])
            trans = np.minimum(39.0, 7.0 * dr + 2.0 * dr**2)
            dp = np.zeros(len(possible))
            parents = []
            for row in np.vstack((unary, unary)):
                mat = dp[:, None] - trans
                parents.append(np.argmax(mat, axis=0))
                dp = mat.max(axis=0) + row
                dp -= dp.max()
            j = int(dp.argmax())
            idx = []
            for links in reversed(parents[n:]):
                idx.append(j)
                j = links[j]
            sel = possible[np.asarray(idx[::-1])]
            r = radii[sel]
            cy, cx = center
            dy = yy * spacing[0] - cy
            dx = xx * spacing[1] - cx
            angle = (np.arctan2(dy, dx) % (2 * np.pi)) * n / (2 * np.pi)
            if np.abs(r[0] - r[-1]) > max(2.0, 0.4 * target):
                continue
            radial = np.interp(angle, np.arange(n + 1), np.r_[r, r[0]])
            m = dy**2 + dx**2 <= radial**2
            size = m.sum()
            if size * np.prod(spacing) < req_area or size > 1.02 * area_px or (m & forbidden).any():
                continue
            if np.count_nonzero(m & prior) / size < 0.73:
                continue
            shape_center = np.array(ndi.center_of_mass(m)) * spacing
            drift = np.linalg.norm(shape_center - old_center)
            if drift > max(4.0, 1.45 * sz):
                continue
            med = np.median(im[m])
            q1, q3 = np.quantile(im[m], [0.25, 0.75])
            if med < low or med > high or q3 - q1 > 105:
                continue
            signs = near[np.arange(n), sel] - far[np.arange(n), sel]
            strong = np.abs(signs) >= 15
            edge, edge_n = _native_edge(frame, m, spacing)
            if edge_n < 8 or edge < 0.42 or strong.mean() < 0.32:
                continue
            aligned = np.maximum((signs >= 12).sum(), (signs <= -12).sum()) / n
            if aligned < 0.29:
                continue
            micro_match = (
                np.count_nonzero(m & renal) / max(1, min(size, renal.sum())) if micro else 0.0
            )
            dist = np.linalg.norm(shape_center - expected)
            # Distant partial-volume other organs require a confirmed compact CT
            # border. A few renal pixels can identify a location but cannot define the outline.
            overlap_other = (m & other).sum() / size
            native_strong = edge >= 0.58 and strong.mean() >= 0.55 and aligned >= 0.46
            if micro and not micro_match:
                continue
            # Without a current anatomical island, the next section must
            # contain concentric renal-like soft tissue, close to the tracked
            # prior section's observed HU and shrinking in physical area.
            if not micro and (size > 0.92 * area_px or abs(med - np.median(prior_values)) > 30):
                continue
            score = (
                0.43 * edge
                + 0.32 * strong.mean()
                + 0.25 * aligned
                + 0.20 * micro_match
                - 0.04 * dist
                - 0.12 * overlap_other
                - 0.08 * abs(size / area_px - 0.42)
            )
            if native_strong and (overlap_other <= 0.72 or micro_match >= 0.22 or edge >= 0.79):
                candidates.append((float(score), m))
            elif size >= 0.08 * area_px and (micro_match >= 0.15 or recent_marker):
                weak.append((float(score), m, center))
    if candidates:
        return max(candidates, key=lambda item: item[0])[1]
    if not weak:
        return None
    # Several nearby centers/radii must agree on a compact core. This permits
    # incomplete edges near a small correctly located anatomy island, but never
    # uses a weak edge by itself to extend past a model endpoint.
    weak.sort(key=lambda item: item[0], reverse=True)
    best = weak[0][1]
    consistent = []
    for score, m, center in weak:
        if score < weak[0][0] - 0.18:
            break
        if 2 * np.count_nonzero(m & best) / (m.sum() + best.sum()) >= 0.56:
            consistent.append((m, center))
        if len(consistent) >= 15:
            break
    if len(consistent) < 3:
        return None
    origins = np.array([c for m, c in consistent])
    if np.linalg.norm(np.ptp(origins, axis=0)) < min(1.4, 0.15 * radius):
        return None
    votes = np.sum([m for m, c in consistent], axis=0)
    core = votes >= max(2, np.ceil(0.63 * len(consistent)))
    if core.sum() * np.prod(spacing) < req_area:
        return None
    return core


def _small_cap(
    image, previous, old_image, previous_center, slope, sz, syx, organ, kidney, recent_marker
):
    y, x = np.nonzero(previous)
    if len(y) < 3:
        return None
    spacing = np.asarray(syx)
    same = (kidney, 24 if kidney == 2 else 23)
    opposite = (3, 23) if kidney == 2 else (2, 24)
    other = ~np.isin(organ, (0, *same))
    pads = np.ceil((max(5.0, 1.6 * sz) + 4.0) / spacing).astype(int)
    box = (
        slice(max(0, y.min() - pads[0]), min(image.shape[0], y.max() + pads[0] + 1)),
        slice(max(0, x.min() - pads[1]), min(image.shape[1], x.max() + pads[1] + 1)),
    )
    prior = previous[box]
    frame = np.asarray(image[box], np.float32)
    before = np.asarray(old_image[box], np.float32)
    if not np.isfinite(frame).all() or not np.isfinite(before).all():
        return None
    old_sd = _signed_distance_mm(prior, syx)
    core = old_sd < -1.0 if np.count_nonzero(old_sd < -1.0) >= 4 else prior
    ring = (old_sd >= 2.0) & (old_sd <= 5.0)
    if ring.sum() < 8:
        return None
    fg = float(np.median(before[core]))
    bg = float(np.median(before[ring]))

    im = ndi.gaussian_filter(frame, np.asarray((0.65, 0.65)) / spacing)
    # Re-estimate the surrounding tissue on the *new* slice. The previous CT
    # supplies the polarity; partial volume is allowed to weaken at the tip.
    cur_bg = float(np.median(im[ring]))
    shift = np.maximum(-max(2.0, sz), np.minimum(max(2.0, sz), slope * sz))
    expect = (previous_center + shift) - np.array((box[0].start, box[1].start)) * spacing
    choices = []
    prior_n = prior.sum()
    polarity = np.sign(fg - bg)
    for fraction in (0.32, 0.50, 0.68):
        thresh = max(13.0, min(abs(fg - bg), abs(fg - cur_bg)) * fraction)
        comps, n = ndi.label((im - cur_bg) * polarity >= thresh)
        if not n:
            continue
        counts = np.bincount(comps[prior], minlength=n + 1)[1:]
        if not counts.any():
            continue
        pick = int(np.argmax(counts) + 1)
        candidate = comps == pick
        size = int(candidate.sum())
        if (
            size * spacing.prod() < 2.7
            or size < 6
            or size > 1.12 * prior_n
            or counts[pick - 1] < 0.60 * size
        ):
            continue
        if _touches_edge(candidate) or np.count_nonzero(candidate & other[box]) > 0.22 * size:
            continue
        cy, cx = ndi.center_of_mass(candidate)
        center = np.array((cy, cx)) * spacing
        delta = np.linalg.norm(center - expect)
        if delta > max(3.0, 1.1 * sz):
            continue
        quality, number = _native_edge(frame, candidate, spacing)
        if number < 6 or quality < 0.65:
            continue
        # Prefer the observed border, then a physically coherent change.
        score = quality - 0.035 * delta - 0.12 * abs(size / prior_n - 0.76)
        choices.append((score, candidate.copy()))
    if not choices:
        origin = np.array((box[0].start, box[1].start))
        best = _compact_cap_candidate(
            frame,
            before,
            prior,
            spacing,
            origin,
            previous_center + shift,
            sz,
            organ[box],
            same,
            opposite,
            recent_marker,
        )
        if best is None:
            return None
    else:
        best = max(choices, key=lambda u: u[0])[1]
    answer = np.zeros(image.shape, bool)
    answer[box] = best
    return answer


def _extend_visible_caps(
    volume, working, local, result, z, labels, kidney, limits, spacing, progress
):
    sx, sy, sz = spacing
    syx = np.asarray((sy, sx))
    same = (kidney, 24 if kidney == 2 else 23)
    occupied = working.any(axis=(1, 2))
    area = np.count_nonzero(result, axis=(1, 2))
    extended = []
    for d in (-1, 1):
        order = np.arange(z, len(result) if d > 0 else -1, d)
        order = order[
            : next(
                (i for i, k in enumerate(order[1:], 1) if occupied[k] or not area[k]), len(order)
            )
        ]
        if len(order) < 4:
            continue
        end = int(order[-1])
        mask = result[end] != 0
        start_area = int(mask.sum())
        # A locally recovered pole already far beyond the anatomical reference
        # has one independent support. Do not create another unsupported tail.
        if abs(end - int(np.clip(end, *limits))) * sz > max(4.5, sz):
            continue
        recent = order[-max(3, round(12 / sz)) :]
        crest = area[order].max()
        if (
            (start_area < 0.018 * crest and start_area * sx * sy < 24.0)
            or start_area > 0.45 * crest
            or (start_area > 0.12 * crest and start_area > 0.85 * area[recent].max())
        ):
            continue
        yy, xx = ndi.center_of_mass(mask)
        center = np.array([yy, xx]) * syx
        oy, ox = ndi.center_of_mass(result[order[-2]] != 0)
        slope = (center - np.array([oy, ox]) * syx) / sz
        added = []
        for k in range(end + d, len(result) if d > 0 else -1, d):
            if (
                occupied[k]
                or area[k]
                or abs(k - end) * sz
                > min(17.0, max(6.0, 2.4 * np.sqrt(start_area * sx * sy / np.pi) + sz))
            ):
                break
            # A continuing local contour of comparable area has already been
            # adjudicated by anatomy and the CT disagreement review. A radial
            # sub-contour inside that rejected trace is not independent evidence.
            raw_area = np.count_nonzero(local[k])
            if 0.25 * mask.sum() <= raw_area <= 3 * mask.sum():
                break
            if progress:
                progress(len(result) - 1)
            previous_organ = np.isin(labels[k - d], same)
            marker_size = np.count_nonzero(previous_organ)
            recent_marker = (
                5 <= marker_size <= 0.31 * mask.sum()
                and np.count_nonzero(previous_organ & mask) >= 0.30 * marker_size
            )
            next_mask = _small_cap(
                volume[k],
                mask,
                volume[k - d],
                center,
                slope,
                sz,
                syx,
                labels[k],
                kidney,
                recent_marker,
            )
            if next_mask is None:
                break
            added.append((k, next_mask))
            old = center
            center = np.asarray(ndi.center_of_mass(next_mask)) * syx
            slope = (center - old) / sz
            mask = next_mask
            if mask.sum() * sx * sy < 3.0:
                break
        # Sustained non-tapering small vessels are not renal poles.
        if len(added) > 1 and added[-1][1].sum() > 0.82 * start_area:
            continue
        for k, m in added:
            result[k][m] = working[z].max()
            extended.append(int(k))
    return extended


def _locally_supported_model_trim(
    volume, working, local, fused, z, labels, kidney, baseline, spacing
):
    """Protect a native, tapering direction when the model misses most of the manual seed."""
    sx, sy, sz = spacing
    same = (kidney, 24 if kidney == 2 else 23)
    opposite = (3, 23) if kidney == 2 else (2, 24)
    seed = working[z] != 0
    coverage = np.count_nonzero(seed & np.isin(labels[z], same)) / seed.sum()
    if coverage >= 0.50:
        return ()
    result = []
    occupied = working.any(axis=(1, 2))
    sizes = np.count_nonzero(local, axis=(1, 2))
    for direction, base_end in zip((-1, 1), baseline, strict=True):
        order = np.arange(z + direction, len(local) if direction > 0 else -1, direction)
        barriers = np.flatnonzero(occupied[order] | (sizes[order] == 0))
        if len(barriers):
            order = order[: barriers[0]]
        if not len(order):
            continue
        # A model that adds extent to local tracking is unaffected, even if
        # the seed includes disease outside the normal-organ reference.
        extra = order[(order - base_end) * direction > 0]
        if len(extra) < 3 or len(extra) * sz < max(7.5, 2 * sz):
            continue
        n = max(1, len(extra) // 3)
        if np.median(sizes[extra[-n:]]) > 0.75 * np.median(sizes[extra[:n]]):
            continue
        sampled = extra[
            np.unique(np.rint(np.linspace(0, len(extra) - 1, min(8, len(extra)))).astype(int))
        ]
        measured = 0
        for k in sampled:
            m = local[k] != 0
            if np.any(m & np.isin(labels[k], opposite)):
                break
            previous = local[k - direction] != 0
            shared = np.count_nonzero(m & previous)
            if shared < 0.52 * min(m.sum(), previous.sum()):
                break
            if np.count_nonzero(m & ~np.isin(labels[k], (0, *same))) > 0.37 * m.sum():
                break
            edge, number = _native_edge(volume[k], m, np.array((sy, sx)))
            if number >= 7 and edge >= 0.62:
                measured += 1
        else:
            if measured >= max(3, int(np.ceil(0.60 * len(sampled)))):
                for k in order:
                    fused[k] = local[k]
                result.append(int(direction))
    return tuple(result)


def renal_terminal_reviews(working, local, fused, seed_index, affine):
    """Locate an observable local/model conflict or a still-large disappearing cap.

    Each result names source ZYX indices, including the first unaccepted source
    slice to review. Marks belong to the current seed's editable interval.
    """
    sx, sy, sz = _ct_spacing(affine)
    protected = np.any(working, axis=(1, 2))
    area = np.count_nonzero(fused, axis=(1, 2))
    local_area = np.count_nonzero(local, axis=(1, 2))
    reviews = []
    for direction in (-1, 1):
        ordered = np.arange(seed_index, len(area) if direction > 0 else -1, direction)
        barriers = np.flatnonzero(protected[ordered[1:]] | (area[ordered[1:]] == 0))
        if not len(barriers):
            continue
        accepted = ordered[: int(barriers[0]) + 1]
        end = int(accepted[-1])
        following = end + direction
        if len(accepted) < 3 or protected[following]:
            continue
        recent = accepted[-max(3, int(np.ceil(15 / sz)) + 1) :]
        peak = int(area[accepted].max())
        fraction = area[end] / max(1, peak)
        radius = np.sqrt(area[end] * sx * sy / np.pi)
        disagree = []
        for k in recent:
            k = int(k)
            if not local_area[k] or local_area[k] < 0.25 * peak:
                continue
            current = fused[k] != 0
            original = local[k] != 0
            together = np.count_nonzero(current & original)
            dice = 2 * together / (area[k] + local_area[k])
            if local_area[k] >= 2.25 * area[k] and dice <= 0.55:
                disagree.append(k)
        near_dispute = any(abs(k - end) * sz <= 6 for k in disagree)
        sustained = any(abs(b - a) == 1 for a, b in zip(disagree, disagree[1:]))  # noqa: B905
        diverged = near_dispute and sustained
        # A large cross-section can legitimately terminate on a thick acquired
        # slice. The following source layer is a review target, never filled
        # merely because the last accepted section was large.
        abrupt = fraction >= 0.085 and radius >= max(4.0, 1.2 * sz)
        if not diverged and not abrupt:
            continue
        start = next((int(k) for k in recent if int(k) in disagree), end) if diverged else end
        last = following
        for offset in range(2, min(4, max(2, int(np.ceil(8 / sz)))) + 1):
            index = end + direction * offset
            if not 0 <= index < len(area) or protected[index] or area[index]:
                break
            last = index
        reviews.append(
            {
                "direction": direction,
                "reason": "local_model_divergence" if diverged else "abrupt_terminal_section",
                "first_z0": min(start, last),
                "last_z0": max(start, last),
                "last_accepted_z0": end,
                "focus_z0": following,
            }
        )
    return tuple(reviews)


def _supported_terminal_proposals(proposal, working, z, organ_labels, kidney, extended, spacing):
    """Classify CT extrapolations for default acceptance or explicit per-plane review."""
    if not extended:
        return (), ()
    sx, sy, _ = spacing
    same = (kidney, 24 if kidney == 2 else 23)
    by_index = set(int(k) for k in extended)
    confirmed = []
    optional = []
    for direction in (-1, 1):
        run = sorted((k for k in by_index if (k - z) * direction > 0), reverse=direction < 0)
        uncertain = False
        previous_extension_had_island = False
        for position, k in enumerate(run):
            here = proposal[k] != 0
            previous = proposal[k - direction] != 0
            count = np.count_nonzero(here)
            preceding_count = np.count_nonzero(previous)
            if not count or not preceding_count or working[k].any():
                raise ValueError("invalid renal cap outside the editable seed interval")
            current_anatomy = np.isin(organ_labels[k], same)
            island = np.count_nonzero(current_anatomy)
            intersection = np.count_nonzero(here & current_anatomy)
            # A few isolated label pixels or a large organ elsewhere on the
            # slice cannot establish that the candidate is still kidney.
            anchored = (
                island >= 5
                and island * sx * sy >= 1.2
                and island <= 0.35 * preceding_count
                and intersection >= max(3, 0.30 * island)
                and np.count_nonzero(current_anatomy & previous) >= 0.35 * island
            )
            nested = np.count_nonzero(here & previous) >= 0.58 * count
            one_after_island = (
                position > 0
                and previous_extension_had_island
                and count <= 0.94 * preceding_count
                and nested
            )
            has_distal_section = False
            if position == 0 and k + direction in by_index:
                following = proposal[k + direction] != 0
                following_count = np.count_nonzero(following)
                has_distal_section = (
                    following_count <= 0.95 * count
                    and np.count_nonzero(following & here) >= 0.58 * following_count
                )
            # One tail plane with no independent anatomy may be corroborated
            # by a smaller subsequent real CT section. Do not let a run of
            # small unanchored foci repeatedly vouch for one another.
            keep = nested and (anchored or one_after_island or has_distal_section)
            uncertain |= not keep
            if uncertain:
                optional.append((k, proposal[k].copy()))
            else:
                confirmed.append(k)
            previous_extension_had_island = anchored
        for k, _ in optional:
            if (k - z) * direction > 0:
                proposal[k] = 0
    return tuple(sorted(confirmed)), tuple(sorted(optional, key=lambda pair: pair[0]))


def _side_for_unmatched_seed(labels, local, valid, pixel_area):
    # A mass can displace normal renal tissue completely off the manual section.
    # Require repeated agreement with one renal side within the same editable path.
    votes = np.zeros(2, dtype=int)
    hits_total = np.zeros(2, dtype=int)
    for k in valid:
        current = local[k] != 0
        renal = (labels[k] == 2, labels[k] == 3)
        for side, (core, cyst) in enumerate(zip(renal, (24, 23), strict=True)):
            pair = core | (labels[k] == cyst)
            hits = np.count_nonzero(pair & current)
            hits_total[side] += hits
            if hits * pixel_area >= 35 and hits > 0.35 * pair.sum() and (core & current).any():
                if all(a.any() for a in renal):
                    right_x, left_x = (np.mean(np.nonzero(a)[1]) for a in renal)
                    if right_x >= left_x:
                        return None
                votes[side] += 1
    side = int(np.argmax(votes))
    if votes[side] < 3 or hits_total[1 - side] > 0.08 * hits_total[side]:
        return None
    return (2, 3)[side]


def _competing_ct_fraction(hu, local, names, organ, spacing):
    claimed = names == organ
    match = claimed & local
    count = int(match.sum())
    fraction = count / max(1, local.sum())
    if fraction < 0.12 or count * np.prod(spacing) < 45:
        return 0.0
    # Evidence must extend independently outside the original object in the same organ.
    cc, _ = ndi.label(claimed)
    ids = np.bincount(cc[match])
    ids[0] = 0
    region = cc == ids.argmax()
    inside = region & local
    distance = ndi.distance_transform_edt(~local, sampling=spacing)
    outside = region & (distance > 2) & (distance < 19)
    if outside.sum() * np.prod(spacing) < 35 or outside.sum() < 0.12 * inside.sum():
        return 0.0
    a = np.percentile(hu[inside], (25, 50, 75))
    b = np.percentile(hu[outside], (25, 50, 75))
    if np.max(np.abs(a - b)) > max(24, 0.8 * (b[2] - b[0])):
        return 0.0
    return float(inside.sum() / local.sum())


def _restrict_organ_takeover(volume, working, local, labels, z, affine, progress=None):
    """Return changed native planes after a contacting solid organ takes over the distal path."""
    syx = np.linalg.norm(affine[:3, :3], axis=0)[[1, 0]]
    area = np.prod(syx)
    dz = np.linalg.norm(affine[:3, 2])
    occupied = working.any(axis=(1, 2))
    active = local.any(axis=(1, 2))
    runs = []
    for d in (-1, 1):
        run = []
        for k in range(z + d, -1 if d < 0 else len(local), d):
            if occupied[k] or not active[k]:
                break
            run.append(k)
        runs.append(run)
    valid = [*runs[0], z, *runs[1]]
    kidney = _side_for_unmatched_seed(labels, local, valid, area)
    if kidney is None:
        return (), ()
    footprint = np.zeros(local.shape[1:], bool)
    for k in valid:
        footprint |= local[k] != 0
    rr, cc = np.nonzero(footprint)
    ypad, xpad = np.ceil(22 / syx).astype(int)
    box = (
        slice(max(0, rr.min() - ypad), min(local.shape[1], rr.max() + ypad + 1)),
        slice(max(0, cc.min() - xpad), min(local.shape[2], cc.max() + xpad + 1)),
    )
    full_local = local
    local = local[(slice(None), *box)]
    foreground = local != 0
    labels = labels[(slice(None), *box)]
    volume = volume[(slice(None), *box)]
    changes = []
    uncertain = []
    for run in runs:
        if len(run) < 4 or len(run) * dz < 10:
            continue
        # Liver and spleen can present a solid CT boundary closely resembling a renal mass.
        for organ in (1, 5):
            if np.mean(labels[z][foreground[z]] == organ) > 0.25:
                continue
            scores = []
            for k in run:
                if progress:
                    progress(k)
                scores.append(
                    _competing_ct_fraction(volume[k], foreground[k], labels[k], organ, syx)
                )
            scores = np.asarray(scores)
            fractions = np.array([np.mean(labels[k][foreground[k]] == organ) for k in run])
            strong = fractions >= 0.60
            # Before the local tracker engulfs the whole organ there must be
            # comparable CT tissue demonstrably outside the original path on multiple sections.
            if np.count_nonzero(scores >= 0.40) < 2:
                continue
            strong_length = max(2, int(np.ceil(8 / dz)))
            present = (
                np.convolve(strong.astype(int), np.ones(strong_length, int), mode="valid")
                if len(strong) >= strong_length
                else []
            )
            windows = np.flatnonzero(np.asarray(present) == strong_length)
            if not len(windows):
                continue
            start = int(windows[0])
            # A transient acquisition disagreement in the middle of the kidney must not truncate it.
            if not np.all(fractions[start:] >= 0.40):
                continue
            # Mere first contact is not descent into another organ: its supported area
            # must reach at least half the remaining primary region before we edit it.
            while start and fractions[start - 1] >= 1 / 3 and scores[start - 1] > 0.0:
                start -= 1
            if start == 0 and np.mean(labels[z][foreground[z]] == organ) > 0.12:
                continue
            previous = foreground[run[start - 1]] if start else foreground[z]
            stopped = False
            for pos in range(start, len(run)):
                k = run[pos]
                raw = foreground[k]
                if stopped:
                    changes.append((k, np.zeros_like(local[k])))
                    continue
                if np.count_nonzero(raw & (labels[k] == kidney)) > 0.25 * raw.sum():
                    previous = raw
                    continue
                competing = labels[k] == organ
                # Recover the residual mass connected to the preceding kidney without imposing
                # the shape or endpoint of a normal-kidney model.
                residual = raw & ~competing
                cc, n = ndi.label(residual)
                overlap = np.bincount(cc[previous], minlength=n + 1)
                overlap[0] = 0
                if n and overlap.max():
                    chosen = cc == overlap.argmax()
                    overlap_fraction = float((previous & chosen).sum() / chosen.sum())
                else:
                    chosen = np.zeros_like(raw)
                    overlap_fraction = 0.0
                # If the next acquired layer is also almost entirely competing
                # tissue and the residual spur has no corroborating continuation,
                # expose this one equivocal plane for explicit review.
                corroborated = True
                if pos + 1 < len(run) and fractions[pos + 1] > 0.75:
                    next_k = run[pos + 1]
                    next_free = foreground[next_k] & (labels[next_k] != organ)
                    corroborated = np.count_nonzero(next_free & chosen) >= 0.25 * chosen.sum()
                if not chosen.any() or (
                    fractions[pos] >= 0.60
                    and chosen.sum() < 0.20 * raw.sum()
                    and (not corroborated or overlap_fraction < 0.72 or chosen.sum() * area < 20)
                ):
                    if chosen.sum() * area >= 20 and overlap_fraction >= 0.50:
                        uncertain.append((k, np.where(chosen, local[k], 0).astype(local.dtype)))
                    stopped = True
                    changes.append((k, np.zeros_like(local[k])))
                    continue
                # Preserve a submillimetric band of compatible partial volume toward the verified residual.
                dist = ndi.distance_transform_edt(~chosen, sampling=syx)
                expanded = chosen | (raw & competing & previous & (dist <= 1.2))
                result = np.where(expanded, local[k], 0).astype(local.dtype)
                if not np.array_equal(result, local[k]):
                    changes.append((k, result))
                previous = expanded
            break

    def full_planes(planes):
        result = []
        for k, plane in planes:
            native = np.zeros_like(full_local[k])
            native[box] = plane
            result.append((k, native))
        return tuple(result)

    return full_planes(changes), full_planes(uncertain)


def fuse_renal_arrays(
    working, local, z, organ_mask, affine, *, volume=None, progress=None, optional_cap_planes=None
):
    out, info = _base_fuse_renal_arrays(
        working, local, z, organ_mask, affine, volume=volume, progress=progress
    )
    if volume is not None and info.get("reason") == "low_or_ambiguous_seed_overlap":
        from workstation_ui.renal_hypodense_lobe import dark_renal_lobe
        reconciled = dark_renal_lobe(volume, working, local, organ_mask, z, affine, progress=progress)
        if reconciled:
            corrected = local.copy()
            for k, plane in reconciled:
                corrected[k] = plane
            if optional_cap_planes is not None:
                optional_cap_planes[:] = []
            return corrected, dict(
                info, used_prior=True, ct_attached_low_density_lobe_z0=tuple(k for k, _ in reconciled),
                terminal_review=renal_terminal_reviews(working, local, corrected, z, affine),
            )
        changes, review_only = _restrict_organ_takeover(
            volume, working, local, organ_mask, z, affine, progress=progress,
        )
        if changes:
            clipped = local.copy()
            for k, plane in changes:
                clipped[k] = plane
            if optional_cap_planes is not None:
                optional_cap_planes[:] = review_only
            return clipped, dict(
                info, used_prior=True, ct_competing_organ_trim_z0=tuple(k for k, _ in changes),
                ct_optional_caps_z0=tuple(k for k, _ in review_only),
                terminal_review=renal_terminal_reviews(working, local, clipped, z, affine),
            )
    if volume is None or not info.get("used_prior"):
        if optional_cap_planes is not None:
            optional_cap_planes[:] = []
        return out, info
    spacing = _ct_spacing(affine)
    kidney = info["kidney_label"]
    restored = _restore_local_boundaries(
        volume,
        working,
        local,
        out,
        z,
        organ_mask,
        kidney,
        info["prior_limits_0based"],
        spacing,
        progress,
    )
    preferred = _locally_supported_model_trim(
        volume, working, local, out, z, organ_mask, kidney, info["candidate_limits_0based"], spacing
    )
    extended = _extend_visible_caps(
        volume,
        working,
        local,
        out,
        z,
        organ_mask,
        kidney,
        info["prior_limits_0based"],
        spacing,
        progress,
    )
    extended, optional = _supported_terminal_proposals(
        out, working, z, organ_mask, kidney, extended, spacing
    )
    reviews = renal_terminal_reviews(working, local, out, z, affine)
    branch_defaults, branch_optional, branch_diagnostics = discover_renal_branch_planes(
        volume, working, out, organ_mask, z, affine, kidney, reviews,
        occupied_optional=(k for k, _ in optional), progress=progress,
    )
    for k, plane in branch_defaults:
        out[k] = plane
    from workstation_ui.renal_visible_section import resolved_superior_sections
    sections = resolved_superior_sections(volume, working, out, local, organ_mask, z, affine, kidney,
                                         reserved=(k for k, _ in branch_defaults))
    for k, plane in sections:
        out[k] = plane
    from workstation_ui.renal_terminal_lobe import terminal_branch_additions
    occupied = working.any(axis=(1, 2))
    superior = slice(None) if affine[2, 2] > 0 else slice(None, None, -1)
    lobes = terminal_branch_additions(
        volume[superior], out[superior], organ_mask[superior],
        kidney, spacing[1::-1], spacing[2], occupied[superior],
    )
    lobe_slices = []
    for index, added in lobes:
        k = index if affine[2, 2] > 0 else len(out) - 1 - index
        out[k, added] = out[z].max()
        lobe_slices.append(k)
    from workstation_ui.renal_prior_switch import retagged_mass_additions

    # Limit this recovery to the seed interval bounded by other manual planes.
    original_indices = np.arange(len(out))
    barriers = np.flatnonzero(occupied & (original_indices != z))
    lower = max(barriers[barriers < z], default=-1)
    upper = min(barriers[barriers > z], default=len(out))
    blocked = occupied | (original_indices <= lower) | (original_indices >= upper)
    retagged = retagged_mass_additions(
        volume[superior], out[superior], organ_mask[superior],
        kidney, spacing[1::-1], spacing[2], blocked[superior],
    )
    retagged_slices = []
    for index, added in retagged:
        k = index if affine[2, 2] > 0 else len(out) - 1 - index
        if blocked[k] or _touches_edge(added):
            break
        out[k, added] = out[z].max()
        retagged_slices.append(k)
    if branch_defaults or sections or lobe_slices or retagged_slices:
        reviews = renal_terminal_reviews(working, local, out, z, affine)

    from workstation_ui.renal_terminal_texture import terminal_texture_additions

    reserved = {k for k, _ in (*optional, *branch_optional)}
    texture_optional = []
    for index, added in terminal_texture_additions(
        volume[superior], out[superior], organ_mask[superior],
        kidney, spacing[1::-1], spacing[2], blocked[superior],
    ):
        k = index if affine[2, 2] > 0 else len(out) - 1 - index
        if blocked[k] or out[k].any() or _touches_edge(added):
            break
        if k not in reserved:
            texture_optional.append((k, added.astype(out.dtype) * out[z].max()))
    if texture_optional:
        direction = 1 if affine[2, 2] > 0 else -1
        if not any(review["direction"] == direction for review in reviews):
            texture_slices = [k for k, _ in texture_optional]
            accepted = np.flatnonzero(out.any(axis=(1, 2)))
            reviews = (*reviews, {
                "direction": direction,
                "reason": "ct_texture_optional",
                "first_z0": min(texture_slices),
                "last_z0": max(texture_slices),
                "last_accepted_z0": int(accepted[-1] if direction > 0 else accepted[0]),
                "focus_z0": texture_slices[0],
            })
        branch_optional = (*branch_optional, *texture_optional)
    optional = tuple(sorted((*optional, *branch_optional), key=lambda pair: pair[0]))
    extent = np.flatnonzero(out.any(axis=(1, 2)) & ~working.any(axis=(1, 2)))
    lo = min(z, int(extent[0])) if len(extent) else z
    hi = max(z, int(extent[-1])) if len(extent) else z
    info = dict(
        info,
        candidate_limits_0based=(lo, hi),
        ct_restored_local_z0=tuple(sorted(restored)),
        ct_extended_caps_z0=tuple(sorted(extended)),
        ct_optional_caps_z0=tuple(k for k, _ in optional),
        ct_preferred_local_directions=preferred,
        ct_branch_default_z0=tuple(k for k, _ in branch_defaults),
        ct_branch_optional_z0=tuple(k for k, _ in branch_optional),
        ct_branch_diagnostics=branch_diagnostics,
        ct_resolved_section_z0=tuple(k for k, _ in sections),
        ct_terminal_lobe_z0=tuple(lobe_slices),
        ct_retagged_mass_z0=tuple(retagged_slices),
        ct_terminal_texture_optional_z0=tuple(k for k, _ in texture_optional),
        terminal_review=reviews,
    )
    if optional_cap_planes is not None:
        optional_cap_planes[:] = optional
    return out, info
