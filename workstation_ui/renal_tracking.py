"""Interactive CPU proposal for one kidney on a near-axial, calibrated CT source grid."""

from dataclasses import dataclass

import numpy as np
from scipy import ndimage as ndi
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import breadth_first_order, maximum_flow


def _cut_contour(log_odds, image):
    """Binary min-cut with unary foreground evidence and contrast-sensitive 4-neighbour edges."""
    nodes = np.arange(image.size, dtype=np.int32).reshape(image.shape)
    left, right = nodes[:, :-1].ravel(), nodes[:, 1:].ravel()
    above, below = nodes[:-1].ravel(), nodes[1:].ravel()
    smooth = ndi.gaussian_filter(image, 0.65)

    def pair_cost(axis):
        gradient = np.diff(smooth, axis=axis) / 24.0
        return (0.15 + 3.7 * np.exp(-0.5 * gradient**2)).ravel()

    horizontal = pair_cost(1)
    vertical = pair_cost(0)
    unary = log_odds.ravel()
    fg, bg = np.flatnonzero(unary > 0), np.flatnonzero(unary < 0)
    source, sink = image.size, image.size + 1
    starts = np.concatenate((left, right, above, below, np.full(len(fg), source), bg))
    ends = np.concatenate((right, left, below, above, fg, np.full(len(bg), sink)))
    costs = np.concatenate((horizontal, horizontal, vertical, vertical, unary[fg], -unary[bg]))
    graph = coo_matrix(
        ((costs * 150).astype(np.int32), (starts, ends)), shape=(sink + 1, sink + 1)
    ).tocsr()
    residual = graph - maximum_flow(graph, source, sink).flow
    residual.eliminate_zeros()
    reachable = breadth_first_order(residual, source, directed=True, return_predecessors=False)
    foreground = np.zeros(sink + 1, dtype=bool)
    foreground[reachable] = True
    return foreground[:source].reshape(image.shape)


def _signed_distance(mask):
    return ndi.distance_transform_edt(mask) - ndi.distance_transform_edt(~mask)


def _intensity_evidence(seed_image, seed):
    # Compare the seeded tissue with a ring around it, retaining heterogeneous renal
    # intensities. Histogram smoothing works in HU and is independent of voxel count.
    bins = np.arange(-250.0, 530.0, 5.0)
    interior = ndi.binary_erosion(seed)
    ring = (ndi.distance_transform_edt(~seed) <= 8) & ~seed
    if interior.sum() < 4 or ring.sum() < 4:
        raise ValueError(
            "需要实心、周围有可见组织的肾脏种子 / Draw a filled renal seed with surrounding tissue"
        )

    def probability(values):
        counts = np.histogram(np.clip(values, bins[0], bins[-1]), bins=bins)[0]
        smooth = ndi.gaussian_filter1d(counts.astype(float), 2)
        return smooth / smooth.sum() + 0.00015

    foreground = probability(seed_image[interior])
    background = probability(seed_image[ring])
    if np.abs(foreground - background).sum() < 0.12:
        raise ValueError("种子与周围组织强度差不足 / Insufficient contrast around the seed")
    return bins, np.clip(np.log(foreground / background), -4, 4)


def _ct_spacing(affine):
    affine = np.asarray(affine, dtype=float)
    if (
        affine.shape != (4, 4)
        or not np.isfinite(affine).all()
        or not np.allclose(affine[3], [0, 0, 0, 1])
    ):
        raise ValueError("缺少完整患者空间 / A complete patient grid is required")
    axes = affine[:3, :3]
    spacing = np.linalg.norm(axes, axis=0)
    if (
        not np.all(spacing > 0)
        or not np.allclose((axes / spacing).T @ (axes / spacing), np.eye(3), atol=1e-4)
        or abs(axes[2, 2]) / spacing[2] < 0.9
    ):
        raise ValueError("请选择近轴位原始 CT 层 / A near-axial CT source stack is required")
    return spacing


def renal_source_ready(source):
    if (
        source.modality != "CT"
        or source.intensity_unit != "HU"
        or not source.geometry.hu_calibrated
        or not source.source_binding
        or not source.geometry_binding
    ):
        return False
    try:
        _ct_spacing(source.affine)
    except ValueError:
        return False
    return True


def propagate_renal_ct(source, working, z, *, progress=None):
    """Propose additions to a source-bound object on calibrated CT."""
    if not renal_source_ready(source):
        raise ValueError("需要有 HU 标定和完整几何的近轴位 CT / Calibrated near-axial CT required")
    return track_renal_seed(source.volume, working, z, affine=source.affine, progress=progress)


def _touches_edge(mask):
    return bool(mask[0].any() or mask[-1].any() or mask[:, 0].any() or mask[:, -1].any())


def _boundary_supported(image, shape):
    """Look for actual CT edges across the external contour, including small poles."""
    boundary = shape & ~ndi.binary_erosion(shape)
    y, x = np.nonzero(boundary)
    if not len(y):
        return False
    # Sample along the local contour normal. Ignore clipped samples; neither crop
    # padding nor an old contour supplies image evidence at a missing boundary.
    distance = _signed_distance(shape)
    dy, dx = np.gradient(ndi.gaussian_filter(distance, 1.0))
    lengths = np.hypot(dy[y, x], dx[y, x])
    good = (
        (lengths > 0.1) & (y >= 3) & (x >= 3) & (y < image.shape[0] - 3) & (x < image.shape[1] - 3)
    )
    if np.count_nonzero(good) < max(4, 0.6 * len(y)):
        return False
    y, x = y[good], x[good]
    step_y = 2.4 * dy[y, x] / lengths[good]
    step_x = 2.4 * dx[y, x] / lengths[good]
    smooth = ndi.gaussian_filter(image, 0.9)
    inner = ndi.map_coordinates(smooth, [y + step_y, x + step_x], order=1)
    outer = ndi.map_coordinates(smooth, [y - step_y, x - step_x], order=1)
    return np.mean(np.abs(inner - outer) >= 12.0) >= 0.25


def _seed_search_window(seed, sx, sy):
    yy, xx = np.nonzero(seed)
    pad_y, pad_x = np.ceil(26 / np.array([sy, sx])).astype(int)
    return (
        slice(max(0, yy.min() - pad_y), min(seed.shape[0], yy.max() + pad_y + 1)),
        slice(max(0, xx.min() - pad_x), min(seed.shape[1], xx.max() + pad_x + 1)),
    )


def _single_path(volume, working, z, *, affine, progress=None, competitor=None):
    """Track one renal seed on a calibrated HU array in native z,y,x order."""
    sx, sy, sz = _ct_spacing(affine)
    if (
        volume.ndim != 3
        or volume.dtype.kind not in "iuf"
        or working.dtype != np.uint8
        or working.shape != volume.shape
        or not 0 <= z < len(volume)
    ):
        raise ValueError("标注与来源网格不符 / Invalid working mask or source slice")
    seed = working[z] != 0
    values = np.unique(working[z][seed])
    if len(values) != 1 or ndi.label(seed)[1] != 1:
        raise ValueError("单层种子须为一个连通的单侧肾脏 / Draw one connected kidney on one slice")
    if _touches_edge(seed):
        raise ValueError("种子触及影像边界 / Seed reaches the image edge")
    box = _seed_search_window(seed, sx, sy)
    shape = np.asarray(seed[box].shape)
    # Keep graph construction local and bounded even for overly large seed regions.
    pitch = max(1.4, np.max(shape * np.array([sy, sx])) / 224)
    reduced = np.maximum(2, np.rint(shape * np.array([sy, sx]) / pitch)).astype(int)
    scale = reduced / shape
    initial = ndi.zoom(seed[box].astype(np.uint8), scale, order=0).astype(bool)

    def plane(index):
        image = ndi.zoom(np.asarray(volume[index][box], np.float32), scale, order=1)
        if not np.isfinite(image).all():
            raise ValueError("CT 包含无效强度 / Non-finite CT intensity in the source region")
        return image

    bins, odds = _intensity_evidence(plane(z), initial)
    if competitor is not None:
        interior = ndi.binary_erosion(initial)
        fg_samples = plane(z)[interior]

        def smooth_probability(samples):
            counts = np.histogram(np.clip(samples, bins[0], bins[-1]), bins=bins)[0]
            density = ndi.gaussian_filter1d(counts.astype(float), 1.35)
            return density / max(1.0, density.sum()) + 0.00015

        rival_odds = np.log(smooth_probability(fg_samples) / smooth_probability(competitor))
        odds = np.minimum(odds, np.clip(1.8 * rival_odds + 0.15, -5, 4))
    occupied = working.any(axis=(1, 2))
    result = working.copy()
    initial_count = int(initial.sum())
    radius_mm = np.sqrt(seed.sum() * sx * sy / np.pi)
    step = int(np.clip(round(1.6 / sz), 1, 8))
    examined = 0
    for direction in (-1, 1):
        previous = initial.copy()
        previous_distance = _signed_distance(previous)
        last_z = z
        stride = step
        while 0 <= last_z + direction < len(volume):
            # Inspect every crossed source slice before writing intermediate slices.
            # This makes a manual slice an immutable boundary even for thin CT stacks.
            count = 0
            for offset in range(1, stride + 1):
                candidate_z = last_z + direction * offset
                if not 0 <= candidate_z < len(volume) or occupied[candidate_z]:
                    break
                count = offset
            if not count:
                break
            current_z = last_z + direction * count
            examined += 1
            if progress is not None:
                progress(min(examined, len(volume) - 1))
            distance_mm = abs(current_z - z) * sz
            if distance_mm > max(115, 3 * radius_mm):
                break
            image = plane(current_z)
            indices = np.clip(np.searchsorted(bins, image) - 1, 0, len(odds) - 1)
            signed_mm = previous_distance * pitch
            # The previous contour is a soft prior. New pixels must also agree with
            # seeded renal tissue, and tissue changes across a sharp edge are costly.
            taper = max(0, distance_mm / radius_mm - 1.45) * 1.35
            unary = odds[indices] + np.clip(signed_mm, -12, 8) / 4.2 - 0.28 - taper
            unary[signed_mm < -9] = -20
            labels, n = ndi.label(_cut_contour(unary, image))
            if not n:
                if count > 1:
                    stride = 1
                    continue
                break
            hits = np.bincount(labels[previous], minlength=n + 1)[1:]
            current = labels == int(np.argmax(hits) + 1)
            area = int(current.sum())
            old_area = int(previous.sum())
            if (
                area < max(6, 0.012 * initial_count)
                or hits.max() < 0.25 * min(area, old_area)
                or area > max(2.0 * old_area, old_area + 30)
                or (area < 0.15 * initial_count and area < 0.20 * old_area)
            ):
                if count > 1:
                    stride = 1
                    continue
                break
            current = ndi.binary_fill_holes(current)
            distance = _signed_distance(current)
            stopped = False
            for j in range(1, count + 1):
                index = last_z + direction * j
                fraction = j / count
                interpolated = (1 - fraction) * previous_distance + fraction * distance
                actual_image = image if j == count else plane(index)
                interpolated_mask = interpolated > 0
                if not _boundary_supported(actual_image, interpolated_mask):
                    stopped = True
                    break
                native = ndi.zoom(interpolated, shape / reduced, order=1) > 0
                # The computational crop is not the edge of the acquired image.
                # Reject actual field-of-view truncation, not contact with that ROI.
                reaches_fov = any(
                    (bounds.start == 0 and np.take(native, 0, axis=axis).any())
                    or (bounds.stop == seed.shape[axis] and np.take(native, -1, axis=axis).any())
                    for axis, bounds in enumerate(box)
                )
                if not native.any() or reaches_fov:
                    stopped = True
                    break
                result[index][box][native] = values[0]
            if stopped:
                break
            last_z, previous, previous_distance = current_z, current, distance
    return result


def _track_features(volume, mask, ordered, sx, sy, check=None):
    rows = []
    for offset, index in enumerate(ordered):
        if check is not None and offset % 12 == 0:
            check(offset)
        yy, xx = np.nonzero(mask[index])
        if not len(yy):
            break
        rows.append(
            (
                xx.mean() * sx,
                yy.mean() * sy,
                len(xx) * sx * sy,
                float(np.median(volume[index][yy, xx])),
            )
        )
    return np.asarray(rows)


def _suspect_switch(features, spacing):
    # Renal lobes can shrink and move quickly near a normal pole. Require a
    # persistent, substantial cross section on the far side of the motion.
    for k in range(1, len(features)):
        future = features[k + max(1, round(10 / spacing)) : k + max(2, round(32 / spacing)) + 1]
        if len(future) * spacing < 10:
            continue
        for lag_mm in (2, 4, 6, 8, 10):
            lag = max(1, round(lag_mm / spacing))
            if lag > k:
                continue
            a, b = features[k - lag], features[k]
            distance = np.linalg.norm(a[:2] - b[:2])
            if distance < max(5.0, 1.6 * lag * spacing):
                continue
            if abs(a[3] - b[3]) <= 10 and b[2] < 1.5 * a[2]:
                continue
            # A lobe or mass can enter the outline across the renal hilum as
            # a polar seed approaches the fuller belly. A short-lived local
            # contraction there is not evidence that the tracked kidney ended.
            before = k - lag
            history = features[: before + 1, 2]
            tip_window = max(1, round(5 / spacing))
            recent = np.median(history[-tip_window:])
            crest = np.percentile(history, 90)
            towards_pole = (
                before * spacing >= 10 and recent < 0.88 * history[0] and recent < 0.80 * crest
            )
            # A competitor may enter abruptly next to the user's seed before
            # any history exists. This route may only replace a contour when
            # renal tissue can still be followed for 10 mm beyond the event.
            immediate = k * spacing <= 12 and b[2] > 1.45 * a[2]
            if not towards_pole and not immediate:
                continue
            if np.median(future[:, 2]) >= 0.6 * a[2] and np.max(future[:, 2]) >= 0.8 * a[2]:
                return k, before, towards_pole
    return None


def _alt_path(vol, base, index, affine, progress, negative=None):
    # Each restart uses exactly one connected machine contour; the input human
    # contour is preserved separately. Disconnected secondary seeds are unsafe.
    labels, count = ndi.label(base[index] != 0)
    if not count:
        return None
    size = np.bincount(labels.ravel())[1:]
    largest = np.argmax(size) + 1
    if size.max() < 0.9 * size.sum():
        return None
    seed = np.zeros(base.shape, np.uint8)
    seed[index][labels == largest] = base[index].max()
    try:
        return _single_path(vol, seed, index, affine=affine, progress=progress, competitor=negative)
    except ValueError:
        return None


def _review_poles(volume, working, z, *, affine, progress=None):
    # The primary pass owns all slice-occupancy, edge and cancellation contracts.
    # A local audit is bounded to the initially seeded renal neighbourhood.
    if progress is not None:
        report_primary = lambda done: progress(done // 2)
    else:
        report_primary = None
    result = _single_path(volume, working, z, affine=affine, progress=report_primary)
    sx, sy, sz = _ct_spacing(affine)
    yy, xx = np.nonzero(working[z])
    py, px = np.ceil(65 / np.array([sy, sx])).astype(int)
    box = (
        slice(max(0, yy.min() - py), min(working.shape[1], yy.max() + py + 1)),
        slice(max(0, xx.min() - px), min(working.shape[2], xx.max() + px + 1)),
    )
    occupied = np.flatnonzero(np.any(working, axis=(1, 2)))
    # Max depth depends on the supplied renal size. Include the complete original
    # excursion so a rejected switch cannot leave a detached terminal island.
    lo = 1 + max(occupied[occupied < z], default=-1)
    hi = min(occupied[occupied > z], default=len(volume))
    extent = np.flatnonzero(np.any(result[lo:hi], axis=(1, 2))) + lo
    lo, hi = extent[0], extent[-1] + 1
    region = (slice(lo, hi), *box)
    vol, mask = volume[region], result[region]
    center = z - lo
    extra_steps = 0

    def report_extra(_):
        nonlocal extra_steps
        if progress is not None:
            extra_steps += 1
            progress(min(len(volume) - 1, (len(volume) + extra_steps) // 2))

    for direction in (-1, 1):
        ordered = np.arange(center, len(mask) if direction == 1 else -1, direction)
        features = _track_features(vol, mask, ordered, sx, sy, report_extra)
        risk = _suspect_switch(features, sz)
        if risk is None:
            continue
        inlet, previous, towards_pole = risk
        event, old = ordered[inlet], ordered[previous]
        # Learn which rival tissue entered the mask beyond the last trustworthy
        # contour. Rerun with that competitor, then check for another switch.
        dilation = ndi.distance_transform_edt(~(mask[old] != 0), sampling=(sy, sx))
        new = (mask[event] != 0) & (dilation > 2.0)
        restart = ordered[max(0, previous - max(1, round(6 / sz)))]
        if new.sum() < 12:
            if towards_pole:
                mask[ordered[inlet:]] = 0
            continue
        repaired = _alt_path(vol, mask, restart, affine, report_extra, vol[event][new])
        if repaired is None:
            if towards_pole:
                mask[ordered[inlet:]] = 0
            continue
        align = _track_features(vol, repaired, ordered[previous:], sx, sy, report_extra)
        failure = _suspect_switch(align, sz)
        first_bad = len(align) if failure is None else failure[0]
        prior_area = features[previous, 2]
        # A genuine renal hilum can shift the centroid abruptly. When a
        # separately fitted competitor-aware path survives this change and
        # converges on the original contour well beyond it, its finite
        # restart window must not shorten the supported original trajectory.
        far = inlet + max(1, round(16 / sz))
        if far < len(features) and far - previous < first_bad:
            far_index = ordered[far]
            u, v = mask[far_index] != 0, repaired[far_index] != 0
            agreement = (
                2 * np.count_nonzero(u & v) / max(1, np.count_nonzero(u) + np.count_nonzero(v))
            )
            if agreement > 0.75 and align[far - previous, 2] > 0.65 * prior_area:
                continue
        if not towards_pole and (first_bad - inlet + previous) * sz < 10:
            continue
        # The original hand-drawn slice remains byte-for-byte immutable, even
        # if a competitor appears immediately beside it.
        first_edit = max(1, previous)
        mask[ordered[first_edit:]] = 0
        accepted = ordered[first_edit : previous + first_bad]
        mask[accepted] = repaired[accepted]
    return result


def _boundary_profile(image, mask, sx, sy, *, collect=False):
    yy, xx = np.nonzero(mask)
    if len(yy) < 15:
        return None
    py, px = np.ceil(18 / np.array([sy, sx])).astype(int)
    ys = slice(max(0, yy.min() - py), min(image.shape[0], yy.max() + py + 1))
    xs = slice(max(0, xx.min() - px), min(image.shape[1], xx.max() + px + 1))
    # Resample the local crop at isotropic in-plane pitch in millimetres.
    zoom = np.asarray((sy, sx)) / 1.25
    m = ndi.zoom(mask[ys, xs].astype(np.uint8), zoom, order=0) != 0
    if m.sum() < 7:
        return None
    im = ndi.zoom(np.asarray(image[ys, xs], np.float32), zoom, order=1)
    sd = ndi.distance_transform_edt(m) - ndi.distance_transform_edt(~m)
    dy, dx = np.gradient(ndi.gaussian_filter(sd, 1.2))
    rim = m & ~ndi.binary_erosion(m)
    ry, rx = np.nonzero(rim)
    length = np.hypot(dy[ry, rx], dx[ry, rx])
    ok = (length > 0.1) & (ry >= 7) & (rx >= 7) & (ry < im.shape[0] - 7) & (rx < im.shape[1] - 7)
    if ok.sum() < 12:
        return None
    ry, rx = ry[ok], rx[ok]
    dy = dy[ry, rx] / length[ok]
    dx = dx[ry, rx] / length[ok]
    im = np.clip(im, -180, 350)
    smooth = ndi.gaussian_filter(im, 0.9)
    coarse = ndi.gaussian_filter(im, 2.0)
    rms = np.sqrt(np.maximum(0, ndi.gaussian_filter(im * im, 2.0) - coarse**2))

    def normal(field, step):
        return ndi.map_coordinates(
            field, [ry + dy * step / 1.25, rx + dx * step / 1.25], order=1, mode="nearest"
        )

    inner, outer = normal(smooth, 2.5), normal(smooth, -2.5)
    far_in, far_out = normal(coarse, 5.5), normal(coarse, -5.5)
    a = inner - outer
    b = far_in - far_out
    # Directionally coherent contrast across independent physical windows, or
    # a substantial local texture transition. Angular continuity distinguishes
    # a closed organ boundary from the visible outer edge of a larger organ.
    var_inner, var_outer = normal(rms, 4.5), normal(rms, -4.5)
    contrast = (abs(a) >= 18) & (abs(b) >= 20) & (a * b > 0)
    textured = (abs(var_inner - var_outer) >= 20) & (abs(b) >= 10)
    supported = contrast | textured
    cy, cx = ndi.center_of_mass(m)
    angle = np.arctan2(ry - cy, rx - cx)
    idx = np.floor((angle + np.pi) * 12 / (2 * np.pi)).astype(int) % 12
    counts = np.bincount(idx, minlength=12)
    vals = np.bincount(idx, weights=supported, minlength=12)
    scores = np.divide(vals, counts, out=np.zeros(12), where=counts > 0)
    open_sector = scores < 0.30

    def max_run(flags):
        run = long = 0
        for state in np.tile(flags, 2):
            run = run + 1 if state else 0
            long = max(long, run)
        return min(12, long)

    exterior = np.empty(0, dtype=np.float32)
    if collect:
        rays = open_sector[idx] & ~supported
        exterior = np.concatenate([normal(im, step)[rays] for step in (-3.5, -6.0, -8.0)])
    return dict(
        exterior=exterior,
        edge=float(supported.mean()),
        open=max_run(open_sector),
        sectors=int((scores >= 0.4).sum()),
        fat=float((far_out < -35).mean()),
        inner=float(np.median(far_in)),
        outer=float(np.median(far_out)),
        texture=float(np.median(var_inner)),
        area=len(yy) * sx * sy,
        cx=float(xx.mean() * sx),
        cy=float(yy.mean() * sy),
    )


def _review_open_arc(v, p, c, order, affine, report):
    """Verify that the kidney's measured outer border continues to close."""
    sx, sy, sz = _ct_spacing(affine)
    if len(order) < 3:
        return
    seed_area = np.count_nonzero(p[c]) * sx * sy

    # An open hilar sector is common. Only act on substantial consecutive
    # silhouettes with multi-scale darkness/texture disagreement over a third
    # of their circumference. One uncertain reslice is not a tissue switch.
    def first_open(sequence, source, start=1):
        onset = None
        clear = False
        for position in range(start, len(sequence)):
            index = sequence[position]
            if position % 8 == 0:
                report(position)
            mask = source[index] != 0
            if not mask.any():
                return None
            profile = _boundary_profile(v[index], mask, sx, sy)
            weak = (
                profile is not None
                and profile["area"] >= max(90.0, 0.12 * seed_area)
                and profile["edge"] < 0.64
                and profile["open"] >= 4
            )
            if not weak:
                onset = None
                clear = False
                continue
            if onset is None:
                onset = position
            clear |= profile["edge"] < 0.52 or profile["open"] >= 5
            if clear and (position - onset + 1) * sz >= 6 and position > onset:
                return onset, position
        return None

    breach = first_open(order, p)
    if breach is None:
        return
    onset, confirmed = breach
    # A small uncertain terminal arc does not warrant reclassifying the tail.
    # The independently checked single-slab shift handles a genuine short jump.
    if (len(order) - onset) * sz < 15:
        return
    samples = []
    for i in range(onset, confirmed + 1):
        k = order[i]
        evidence = _boundary_profile(v[k], p[k] != 0, sx, sy, collect=True)
        if evidence is not None and evidence["exterior"].size:
            samples.append(evidence["exterior"])
    restart = order[max(0, onset - 1 - max(1, round(5 / sz)))]
    if not samples:
        p[order[onset:]] = 0
        return
    # The actual tissue outside a persistently open arc is the negative
    # competitor. Its image values have never been assigned a positive label.
    alt = _alt_path(v, p, restart, affine, report, np.concatenate(samples))
    if alt is None:
        p[order[onset:]] = 0
        return
    stop = first_open(order, alt, start=onset)
    upper = len(order) if stop is None else stop[0]
    valid = np.flatnonzero(~np.any(alt[order[onset:upper]], axis=(1, 2)))
    if len(valid):
        upper = onset + valid[0]
    p[order[onset:]] = 0
    if upper > onset:
        p[order[onset:upper]] = alt[order[onset:upper]]


def _review_short_steps(v, p, c, order, affine, report):
    """Separate a small wrong target that abruptly replaces a renal pole."""
    sx, sy, sz = _ct_spacing(affine)
    if len(order) < 3:
        return
    feat = _track_features(v, p, order, sx, sy, report)
    # A change within one acquired slab describes a different ambiguity from
    # slow motion through neighboring tissue. Require location, intensity,
    # overlap and cross-sectional collapse to concur on this very same step.
    start = max(1, len(order) - max(2, round(32 / sz)))
    for n in range(start, len(order)):
        old, new = feat[n - 1], feat[n]
        dx = np.linalg.norm(new[:2] - old[:2])
        if dx < max(10.0, 3.0 * sz) or abs(new[3] - old[3]) < 17.0 or new[2] >= 0.72 * old[2]:
            continue
        old_plane, new_plane = p[order[n - 1]] != 0, p[order[n]] != 0
        overlap = np.count_nonzero(new_plane & old_plane) / max(1, np.count_nonzero(new_plane))
        intersection = np.count_nonzero(new_plane & old_plane)
        previous_coverage = intersection / max(1, np.count_nonzero(old_plane))
        symmetric_dice = (
            2 * intersection / max(1, np.count_nonzero(old_plane) + np.count_nonzero(new_plane))
        )
        if overlap >= 0.64 and (previous_coverage >= 0.40 or symmetric_dice >= 0.52):
            continue
        off = ndi.distance_transform_edt(~old_plane, sampling=(sy, sx))
        competitor = new_plane & (off > 2.0)
        if competitor.sum() < 12:
            continue
        anchor = order[max(0, n - 1 - max(1, round(6 / sz)))]
        alternate = _alt_path(v, p, anchor, affine, report, v[order[n]][competitor])
        if alternate is None:
            continue
        k = order[n]
        alt = alternate[k] != 0
        # A second positive model must carry some of the original foreground
        # into the new location. A real edge on disconnected tissue is not
        # sufficient to accept it, even for a short terminal excursion.
        agreement = np.count_nonzero(alt & old_plane)
        old_count, alt_count = np.count_nonzero(old_plane), np.count_nonzero(alt)
        remains_displaced = False
        if alt_count and agreement / alt_count >= 0.64:
            yy, xx = np.nonzero(alt)
            new_center = np.array((xx.mean() * sx, yy.mean() * sy))
            displaced = np.linalg.norm(new_center - old[:2]) >= max(10.0, 3.0 * sz)
            changed_tissue = abs(float(np.median(v[k][alt])) - old[3]) >= 17.0
            remains_displaced = (
                displaced
                and changed_tissue
                and agreement / old_count < 0.40
                and 2 * agreement / (old_count + alt_count) < 0.52
            )
        if not alt_count or agreement / alt_count < 0.64 or remains_displaced:
            p[order[n:]] = 0
        else:
            p[order[n:]] = alternate[order[n:]]
        return


def track_renal_seed(volume, working, z, *, affine, progress=None):
    result = _review_poles(volume, working, z, affine=affine, progress=progress)
    sx, sy, sz = _ct_spacing(affine)
    yy, xx = np.nonzero(working[z])
    py, px = np.ceil(80 / np.array([sy, sx])).astype(int)
    box = (
        slice(max(0, yy.min() - py), min(working.shape[1], yy.max() + py + 1)),
        slice(max(0, xx.min() - px), min(working.shape[2], xx.max() + px + 1)),
    )
    occ = np.flatnonzero(working.any(axis=(1, 2)))
    lo = 1 + max(occ[occ < z], default=-1)
    hi = min(occ[occ > z], default=len(working))
    ext = np.flatnonzero(result[lo:hi].any(axis=(1, 2))) + lo
    lo, hi = ext[0], ext[-1] + 1
    sel = (slice(lo, hi), *box)
    v, p = volume[sel], result[sel]
    c = z - lo

    def report(_):
        if progress:
            progress(len(volume) - 1)

    for d in (-1, 1):
        seq = np.arange(c, len(p) if d > 0 else -1, d)
        empty = np.flatnonzero(~np.any(p[seq], axis=(1, 2)))
        order = seq[: empty[0]] if len(empty) else seq
        _review_short_steps(v, p, c, order, affine, report)
        _review_open_arc(v, p, c, order, affine, report)
    return result


def renal_search_window_contacts(candidate, seed_index, proposed, affine):
    """Report sustained contact with an internal face of the primary renal search window."""
    sx, sy, sz = np.linalg.norm(affine[:3, :3], axis=0)
    window = _seed_search_window(candidate[seed_index] != 0, sx, sy)
    faces = []
    for axis, pitch, cross_pitch in ((0, sy, sx), (1, sx, sy)):
        lower, upper = window[axis].start, window[axis].stop
        if lower > 0:
            faces.append((axis, lower, 1, pitch, cross_pitch))
        if upper < candidate.shape[axis + 1]:
            faces.append((axis, upper - 1, -1, pitch, cross_pitch))

    # Require a visible span along the face. Track each face separately so
    # isolated contacts with different faces cannot form a continuous run.
    contact = np.zeros((len(faces), len(candidate)), dtype=bool)
    for index in proposed:
        coordinates = np.nonzero(candidate[index])
        for i, (axis, edge, inward, pitch, cross_pitch) in enumerate(faces):
            distances = inward * (coordinates[axis] - edge) * pitch
            if distances.min() < -1.5:
                continue
            cross_section = coordinates[1 - axis][np.abs(distances) <= 1.5]
            contact[i, index] = np.unique(cross_section).size * cross_pitch >= 3.0
    sustained = np.zeros(len(candidate), dtype=bool)
    for face in contact:
        indices = np.flatnonzero(face)
        for group in np.split(indices, np.flatnonzero(np.diff(indices) != 1) + 1):
            if len(group) > 1 and (group[-1] - group[0]) * sz >= 6.0 - 1e-6:
                sustained[group] = True
    return np.flatnonzero(sustained)


@dataclass(frozen=True)
class RenalModelProposal:
    mask: np.ndarray
    added_slices: tuple[int, ...] = ()
    trimmed_slices: tuple[int, ...] = ()
    used_model: bool = False
    local_mask: np.ndarray | None = None
    terminal_review: tuple[dict, ...] = ()
    optional_cap_planes: tuple[tuple[int, np.ndarray], ...] = ()
    default_branch_slices: tuple[int, ...] = ()
    used_competing_organ_trim: bool = False
    used_hypodense_lobe: bool = False


def renal_model_spacing(affine):
    """Return the spacing of canonical LPS input accepted by the organ model."""
    spacing = _ct_spacing(affine)
    if not np.allclose(affine[:3, :3], np.diag(spacing), rtol=0, atol=1e-4):
        return None
    return spacing


_RENAL_MODEL_SIDES = ((2, 24), (3, 23))


def _usable_model_plane(image, mask, sx, sy):
    yy, xx = np.nonzero(mask)
    py, px = np.ceil(8 / np.array([sy, sx])).astype(int)
    roi = np.s_[
        max(0, yy.min() - py) : yy.max() + py + 1, max(0, xx.min() - px) : xx.max() + px + 1
    ]
    scale = np.asarray((sy, sx)) / 1.25
    crop = np.asarray(image[roi], dtype=np.float32)
    if not np.isfinite(crop).all():
        return False
    sampled_mask = ndi.zoom(mask[roi], scale, order=0, prefilter=False)
    if min(sampled_mask.shape) < 3:
        return False
    return _boundary_supported(ndi.zoom(crop, scale, order=1, prefilter=False), sampled_mask)


def _kidney_bounds(mask):
    return tuple(
        slice(np.flatnonzero(axis)[0], np.flatnonzero(axis)[-1] + 1)
        for axis in [
            np.any(mask, axis=(1, 2)),
            np.any(mask, axis=(0, 2)),
            np.any(mask, axis=(0, 1)),
        ]
    )


def _signed_distance_mm(mask, syx):
    padded = np.pad(mask, 1)
    return (
        ndi.distance_transform_edt(~padded, sampling=syx)
        - ndi.distance_transform_edt(padded, sampling=syx)
    )[1:-1, 1:-1]


def _unsupported_prior_lobe(prior, local, z, sx, sy):
    # A large model-only mass beyond a narrow isthmus can stay connected in
    # 3D while being an anatomically unrelated object. Treat that model-only
    # extension as unsupported. A taper without distal re-expansion is retained.
    area = np.count_nonzero(prior, axis=(1, 2)) * sx * sy
    limits = [int(np.flatnonzero(area)[0]), int(np.flatnonzero(area)[-1])]
    for side, d in enumerate((-1, 1)):
        order = range(z, limits[side] + d, d)
        peak = area[z]
        narrow = None
        for k in order:
            peak = max(peak, area[k])
            if area[k] <= max(8.0, 0.04 * peak):
                if narrow is None:
                    narrow = k
                continue
            if narrow is None or area[k] < max(65.0, 0.16 * peak):
                continue
            distal = np.arange(k, limits[side] + d, d)
            support = 0
            mass = 0
            for j in distal:
                support += np.count_nonzero(prior[j] & (local[j] != 0))
                mass += np.count_nonzero(prior[j])
            if support < 0.15 * mass:
                limits[side] = narrow
                break
            narrow = None
    return tuple(limits)


def _base_fuse_renal_arrays(working, local, z, organ_mask, affine, *, volume=None, progress=None):
    """Pure evaluator. Return (uint8 source-ZYX proposal, evidence dictionary).

    Caller has already established source/patient/geometry/model identity. For
    desktop data use the source-bound reference in the object workflow. Local and prior are never mutated.
    """
    sx, sy, sz = _ct_spacing(affine)
    syx = (sy, sx)
    w = np.asarray(working)
    loc = np.asarray(local)
    labels = np.asarray(organ_mask)
    if (
        w.ndim != 3
        or w.dtype != np.uint8
        or loc.shape != w.shape
        or loc.dtype != w.dtype
        or labels.shape != w.shape
        or labels.dtype != np.uint8
        or not 0 <= z < len(w)
    ):
        raise ValueError("invalid native mask grid or seed")
    seed = w[z] != 0
    tags = np.unique(w[z][seed])
    if len(tags) != 1 or ndi.label(seed)[1] != 1:
        raise ValueError("one connected single-label renal seed required")
    occupied = np.any(w, axis=(1, 2))
    if any(not np.array_equal(w[i], loc[i]) for i in np.flatnonzero(occupied)):
        raise ValueError("local candidate modified an existing annotation")
    if np.any(labels > 24):
        raise ValueError("invalid organ label map")

    def fallback(reason):
        return loc, {"used_prior": False, "reason": reason}

    if renal_model_spacing(affine) is None:
        return fallback("model_orientation")
    if volume is not None and volume.shape != w.shape:
        raise ValueError("CT does not match the native mask grid")
    pairs = [(labels[z] == a) | (labels[z] == b) for a, b in _RENAL_MODEL_SIDES]
    core_x = [np.nonzero(labels[z] == side)[1] for side, _ in _RENAL_MODEL_SIDES]
    if all(axis.size for axis in core_x) and core_x[0].mean() >= core_x[1].mean():
        return fallback("inconsistent_left_right_labels")
    counts = np.array([np.count_nonzero(seed & m) for m in pairs])
    index = int(np.argmax(counts))
    other = 1 - index
    if (
        counts[index] < 0.4 * seed.sum()
        or counts[index] < 0.4 * pairs[index].sum()
        or counts[other] > 0.1 * seed.sum()
        or not np.any(seed & (labels[z] == _RENAL_MODEL_SIDES[index][0]))
    ):
        return fallback("low_or_ambiguous_seed_overlap")
    kidney, cyst = _RENAL_MODEL_SIDES[index]
    kidney3 = (labels == kidney) | (labels == cyst)
    bounds = _kidney_bounds(kidney3)
    organ = kidney3[bounds]
    origin = z - bounds[0].start
    mark = np.zeros(organ.shape, bool)
    mark[origin] = seed[bounds[1:]] & organ[origin]
    components, _ = ndi.label(organ)
    overlap = np.bincount(components[mark])
    overlap[0] = 0
    winning_id = int(np.argmax(overlap))
    if overlap[winning_id] < 0.4 * seed.sum():
        return fallback("no_unique_seed_component")
    component = components == winning_id
    kidney3[bounds] = component
    support = np.flatnonzero(np.any(kidney3, axis=(1, 2)))
    first, last = int(support[0]), int(support[-1])
    if len(support) < 2 or (len(support) - 1) * sz < 5:
        return fallback("no_connected_longitudinal_prior")
    # Work inside a local transverse box containing local proposals, the model
    # component and protected annotations on the actual seed slice.
    y0, x0 = np.nonzero(seed)
    y1, x1 = np.nonzero(np.any(kidney3, axis=0))
    pad = max(4, int(np.ceil(10 / min(syx))))
    y = slice(
        max(0, min(y0.min(), y1.min()) - pad), min(w.shape[1], max(y0.max(), y1.max()) + pad + 1)
    )
    x = slice(
        max(0, min(x0.min(), x1.min()) - pad), min(w.shape[2], max(x0.max(), x1.max()) + pad + 1)
    )
    seed = seed[y, x]
    prior = kidney3[:, y, x]
    first, last = _unsupported_prior_lobe(prior, loc[:, y, x], z, sx, sy)
    dist0 = _signed_distance_mm(prior[z], syx)
    rim = seed & ~ndi.binary_erosion(seed)
    offset = float(np.clip(np.median(dist0[rim]), -2.0, 2.0))
    band = max(3.0, 2.5 + max(0.0, offset))
    protrusion = seed & (dist0 > band)
    seed_center = np.array(ndi.center_of_mass(prior[z]))
    if protrusion.any():
        tumor_distance = ndi.distance_transform_edt(~protrusion, sampling=syx)
        tumor_width = float(np.percentile(dist0[protrusion], 95)) + 3.0
        tumor_depth = max(15.0, 3 * np.sqrt(protrusion.sum() * sx * sy / np.pi))
    opposite = _RENAL_MODEL_SIDES[other]
    out = w.copy()
    direction_limits = []
    for direction in (-1, 1):
        stop = z
        for k in range(z + direction, len(w) if direction > 0 else -1, direction):
            if occupied[k]:
                break
            if progress is not None:
                progress(len(w) - 1)
            ref_index = int(np.clip(k, first, last))
            dz = abs(k - ref_index) * sz
            out[k] = 0
            if dz > 4.5:
                continue
            ref = prior[ref_index]
            if not ref.any():
                continue
            signed = _signed_distance_mm(ref, syx)
            local_plane = loc[k, y, x] != 0
            if dz:
                # A few mm of local taper may survive just outside the prior
                # pole; it must remain compatible with its terminal cross section.
                support_distance = np.hypot(np.maximum(signed, 0), dz)
                allowed = (support_distance <= 4.5) & local_plane
                if allowed.sum() > 1.3 * ref.sum():
                    allowed[:] = False
                proposal = allowed
            else:
                core = signed <= min(0.0, offset + 0.7)
                proposal = core | (local_plane & (signed <= band))
                if protrusion.any() and abs(k - z) * sz <= tumor_depth:
                    shift = np.array(ndi.center_of_mass(ref)) - seed_center
                    moving = ndi.shift(
                        tumor_distance, shift, order=1, mode="constant", cval=1e6, prefilter=False
                    )
                    proposal |= (
                        local_plane
                        & (moving <= max(4.0, 0.3 * abs(k - z) * sz))
                        & (signed <= tumor_width)
                    )
            proposal &= ~np.isin(labels[k, y, x], opposite)
            if proposal.any():
                # A small local trace cannot validate a much larger model contour.
                shared = proposal & local_plane
                if volume is not None and 2 * np.count_nonzero(shared) < np.count_nonzero(proposal):
                    supported = not _touches_edge(proposal) and _usable_model_plane(
                        volume[k, y, x], proposal, sx, sy
                    )
                    if not supported:
                        if not local_plane.any():
                            break
                        proposal = shared
                        if not proposal.any():
                            continue
                out[k, y, x][proposal] = tags[0]
                stop = k
        direction_limits.append(int(stop))
    return out, {
        "used_prior": True,
        "kidney_label": kidney,
        "paired_cyst_label": cyst,
        "seed_prior_dice": float(2 * counts[index] / (seed.sum() + pairs[index].sum())),
        "seed_outside_band": int(protrusion.sum()),
        "seed_offset_mm": offset,
        "prior_limits_0based": (first, last),
        "candidate_limits_0based": tuple(direction_limits),
    }



def renal_terminal_reviews(working, local, fused, seed_index, affine):
    """Report source slices to inspect when a kidney proposal stops."""
    from workstation_ui.renal_refinement import renal_terminal_reviews as reviews

    return reviews(working, local, fused, seed_index, affine)


def fuse_renal_arrays(
    working, local, z, organ_mask, affine, *, volume=None, progress=None, optional_cap_planes=None
):
    """Fuse one source-grid seed and return the default candidate."""
    from workstation_ui.renal_refinement import fuse_renal_arrays as refine

    return refine(
        working, local, z, organ_mask, affine, volume=volume, progress=progress,
        optional_cap_planes=optional_cap_planes,
    )


def propose_renal_with_reference(volume, working, z, *, affine, organ_labels, progress=None):
    """Track from one seed, then reconcile the candidate with a verified organ label volume."""
    local = track_renal_seed(volume, working, z, affine=affine, progress=progress)
    if (
        organ_labels is None
        or organ_labels.dtype != np.uint8
        or organ_labels.shape != volume.shape
        or renal_model_spacing(affine) is None
    ):
        return RenalModelProposal(local)
    optional = []
    fused, evidence = fuse_renal_arrays(
        working,
        local,
        z,
        organ_labels,
        affine,
        volume=volume,
        progress=progress,
        optional_cap_planes=optional,
    )
    if not evidence["used_prior"]:
        return RenalModelProposal(local)
    original = local.any(axis=(1, 2))
    updated = fused.any(axis=(1, 2))
    return RenalModelProposal(
        fused,
        tuple(np.flatnonzero(updated & ~original).tolist()),
        tuple(np.flatnonzero(original & ~updated).tolist()),
        True,
        local,
        evidence.get("terminal_review", ()),
        tuple(optional),
        tuple(sorted(set(evidence.get("ct_branch_default_z0", ()))
                     | set(evidence.get("ct_retagged_mass_z0", ())))),
        bool(evidence.get("ct_competing_organ_trim_z0")),
        bool(evidence.get("ct_attached_low_density_lobe_z0")),
    )
