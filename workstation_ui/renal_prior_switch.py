import numpy as np
from scipy import ndimage as ndi
from scipy.optimize import minimize
from scipy.spatial import ConvexHull


def _largest(mask):
    labels, n = ndi.label(mask, structure=np.ones((3, 3), bool))
    if n == 0:
        return np.zeros_like(mask)
    sizes = np.bincount(labels.ravel())
    sizes[0] = 0
    return labels == sizes.argmax()


def _distance(mask, spacing):
    return ndi.distance_transform_edt(~mask, sampling=spacing)


def _convex_anchor(m):
    pts = np.argwhere(m)
    if len(pts) < 5 or np.linalg.matrix_rank(pts - pts.mean(axis=0)) < 2:
        return m
    h = ConvexHull(pts)
    out = np.zeros_like(m)
    lo = pts.min(axis=0)
    hi = pts.max(axis=0)
    Y, X = np.mgrid[lo[0] : hi[0] + 1, lo[1] : hi[1] + 1]
    q = np.c_[Y.ravel(), X.ravel()]
    inside = np.all(q @ h.equations[:, :2].T + h.equations[:, 2] < 1e-6, axis=1)
    out[Y.ravel()[inside], X.ravel()[inside]] = True
    return out


def _ellipse(m, sp):
    pts = np.argwhere(m) * sp
    center = pts.mean(axis=0)
    eig, B = np.linalg.eigh(np.cov(pts.T))
    r = np.sqrt(np.maximum(eig, 1)) * 2
    return center, B, r


def _fit_surface(mask, core, native_plane, origin, sp, ratio):
    center, B, r = _ellipse(mask, sp)
    # Sample the acquired plane, including any real halo outside the candidate crop.
    u = ndi.gaussian_filter(native_plane.astype("f"), 1.2 / sp)
    a = np.arange(0, 2 * np.pi, 2 * np.pi / 64)
    direction = np.c_[np.cos(a), np.sin(a)]
    core_center = np.array(ndi.center_of_mass(core)) * sp
    expected = np.clip(np.sqrt(ratio), 0.47, 1.04)

    def evaluate(vec):
        cy, cx, fac0, fac1, turn = vec
        c = center + [cy, cx]
        cs = np.cos(turn)
        ss = np.sin(turn)
        rot = B @ np.array([[cs, -ss], [ss, cs]])
        axes = r * np.array([fac0, fac1])
        boundary = c + (direction * axes) @ rot.T
        normal = (direction / axes) @ rot.T
        normal /= np.linalg.norm(normal, axis=1)[:, None]

        def sample(rad):
            return ndi.map_coordinates(
                u, ((boundary + rad * normal) / sp + origin).T, order=1, mode="constant", cval=np.nan
            )

        profile = np.array([sample(d) for d in (-3, -1.1, 1.1, 3, 5)])
        if not np.isfinite(profile).all():
            return 1e3
        inside, mid_i, mid_o, outside, beyond = profile
        delta = inside - outside
        near = mid_i - mid_o
        edge = (
            np.minimum(np.abs(near) / 18, 1)
            * np.minimum(np.abs(delta) / 25, 1)
            * (near * delta > 0)
        )
        support = np.mean(edge * np.where(delta > 0, 1.0, 0.45))
        fat = np.mean(beyond < -30)
        contact = min(fat / 0.16, 1.0)
        # The source kidney-mass part must still be inside bodily tissue on all but its extreme rim.
        bad = np.mean(inside < -15)
        dcent = np.linalg.norm((c - core_center) @ rot / axes)
        return (
            -support
            - 0.28 * contact
            + 1.8 * bad
            + 0.05 * dcent**2
            + 0.15 * ((fac0 - expected) ** 2 + (fac1 - expected) ** 2)
        )

    # Multiple deterministic starts cope with loss of centre and abrupt shrinkage at a tip.
    seeds = []
    dc = np.clip(core_center - center, -8, 8)
    for ay, ax in [(0, 0), tuple(dc), (4, 0), (-4, 0), (0, 4), (0, -4)]:
        for f in [expected, max(0.47, expected - 0.15), min(1.1, expected + 0.12)]:
            seeds.append((ay, ax, f, f, 0))
    lo = max(0.38, 0.84 * expected)
    hi = min(1.10, 1.18 * expected)
    bounds = [(-11, 11), (-11, 11), (lo, hi), (lo, hi), (-0.35, 0.35)]
    best = min(
        (
            minimize(
                evaluate,
                np.clip(x, np.asarray(bounds)[:, 0], np.asarray(bounds)[:, 1]),
                method="Powell",
                bounds=bounds,
                options={"xtol": 0.08, "ftol": 0.002, "maxiter": 20},
            )
            for x in sorted(seeds, key=evaluate)[:3]
        ),
        key=lambda m: m.fun,
    )
    cy, cx, f0, f1, t = best.x
    c = center + [cy, cx]
    C, S = np.cos(t), np.sin(t)
    rot = B @ np.array([[C, -S], [S, C]])
    yy, xx = np.indices(mask.shape)
    uv = (np.stack((yy * sp[0] - c[0], xx * sp[1] - c[1]), axis=-1) @ rot) / (
        r * np.array([f0, f1])
    )
    fitted = np.sum(uv**2, axis=-1) <= 1
    return fitted, best.fun, best.x, expected


def _unsupported_low_attenuation(image, pixel_area):
    """Find definite gas and spatially resolved very low attenuation on native CT."""
    structure = np.ones((3, 3), bool)
    deep, count = ndi.label(image <= -75, structure=structure)
    if not count:
        return image <= -450
    area = np.bincount(deep.ravel()) * pixel_area
    resolved = area >= 4.0
    resolved[0] = False
    # Follow only connected low values. Low-enhancing tissue and isolated noisy
    # negative samples do not by themselves establish a resolved cavity.
    # A less negative border can contain mixed enhancing tissue, so leave it intact.
    low_region = ndi.binary_propagation(resolved[deep], structure=structure, mask=image <= -65)
    return (image <= -450) | low_region


def retagged_mass_additions(
    volume, default, labels, kidney, spacing, step_mm, occupied=None, *, details=None
):
    """Follow an ipsilateral mass only following an abrupt, confirmed kidney-to-neighbour relabel."""
    if kidney != 2 or not 0 < step_mm <= 5.01 or volume is None:
        return []
    if volume.shape != default.shape or labels.shape != default.shape or default.ndim != 3:
        return []
    syx = np.asarray(spacing, float)
    area = float(syx.prod())
    prior_pair = (2, 24)
    competitor = 5
    present = np.flatnonzero(np.asarray(default).any(axis=(1, 2)))
    if len(present) < 4 or syx.shape != (2,) or not np.isfinite(syx).all() or (syx <= 0).any():
        return []
    answer = []
    for z in present:
        if (
            z < 3
            or present[-1] - z > max(3, int(np.ceil(32 / step_mm)))
            or (occupied is not None and occupied[z])
        ):
            continue
        now = default[z] != 0
        prev = default[z - 1] != 0
        older = default[z - 2] != 0
        upstream = prev & np.isin(labels[z - 1], prior_pair)
        current_liver = labels[z] == competitor
        switch = _largest(upstream & current_liver & ~now)
        N = int(switch.sum())
        if N * area < 150 or N < 0.14 * upstream.sum():
            continue
        if (switch & older & np.isin(labels[z - 2], prior_pair)).sum() < 0.80 * N:
            continue
        dist = _distance(switch, syx)
        y, x = np.nonzero(switch)
        # A clipped upstream anchor cannot establish the original mass perimeter.
        first, last = np.array([y.min(), x.min()]), np.array([y.max(), x.max()])
        native_room = np.minimum(first, np.asarray(now.shape) - 1 - last) * syx
        if np.any(native_room < 5):
            continue
        pad = np.ceil(25 / syx).astype(int)
        sy = slice(max(0, y.min() - pad[0]), min(now.shape[0], y.max() + pad[0] + 1))
        sx = slice(max(0, x.min() - pad[1]), min(now.shape[1], x.max() + pad[1] + 1))
        sl = (sy, sx)
        local = switch[sl]
        dist = dist[sl]
        # A genuine continuing mass retains its measured attenuation when the model
        # changes organ. A sudden change to normal liver is a separate event.
        if not all(np.isfinite(volume[h][sl]).all() for h in (z - 2, z - 1, z)):
            continue
        source_hu = [np.median(volume[h][sl][local]) for h in (z - 2, z - 1, z)]
        if not np.isfinite(source_hu).all() or np.ptp(source_hu) > 25:
            continue
        ring = (dist >= 7) & (dist <= 18)
        bg = ring & (labels[z][sl] == competitor) & ~now[sl]
        par = prev[sl] & (labels[z - 1][sl] == kidney) & (dist > 5)
        if bg.sum() * area < 70 or par.sum() * area < 70:
            continue
        proxy = np.median(volume[z][sl][bg])
        parhu = np.median(volume[z - 1][sl][par])
        # Require an independently visible hypodense subregion even while the fixed model
        # still confidently called this kidney on two consecutive native planes.
        if parhu - np.median(volume[z - 1][sl][local]) < 22:
            continue
        past = ndi.gaussian_filter(volume[z - 1][sl].astype("f"), 1.6 / syx)
        tissue = ndi.distance_transform_edt(past > -10, sampling=syx) > 2
        seed = (dist <= 5) & (past > 0) & (past < proxy - 12) & tissue & prev[sl]
        core = _largest(ndi.binary_opening(seed, structure=np.ones((3, 3), bool)))
        if core.sum() * area < 60:
            continue
        if details is not None:
            details.append(
                dict(
                    z=z + 1,
                    anchor_mm2=N * area,
                    parhu=float(parhu),
                    proxy=float(proxy),
                    core=core.sum(),
                )
            )
        initial = float(core.sum())
        last = core
        anchor = _convex_anchor(_largest(prev[sl] & ~(now[sl]) & (dist <= 4)))
        if anchor.sum() * area < 150:
            continue
        fitted = anchor
        last_core_area = None
        for k in range(
            z, min(len(volume), z + int(np.floor(21 / step_mm)) + 1, int(present[-1]) + 1)
        ):
            if not default[k].any() or (occupied is not None and occupied[k]):
                break
            if not np.isfinite(volume[k][sl]).all():
                break
            sm = ndi.gaussian_filter(volume[k][sl].astype("f"), 1.6 / syx)
            near = (_distance(last, syx) < 6) & (dist < 10)
            liver = ring & (labels[k][sl] == competitor) & ~default[k][sl].astype(bool)
            if liver.sum() * area < 70:
                break
            level = np.median(sm[liver])
            # Native tissue depth and minimum resolved width reject fat/liver interface stripes.
            depth = ndi.distance_transform_edt(sm > -10, sampling=syx)
            low = (
                (sm > 0)
                & (sm < level - 11)
                & (depth > 2.4)
                & near
                & np.isin(labels[k][sl], (0, competitor, *prior_pair))
            )
            low = ndi.binary_opening(low, structure=np.ones((3, 3), bool))
            L, n = ndi.label(low, structure=np.ones((3, 3), bool))
            if not n:
                break
            votes = np.bincount(L[last], minlength=n + 1)
            votes[0] = 0
            pick = int(votes.argmax())
            if not votes[pick] or not pick:
                break
            selected = L == pick
            count = selected.sum()
            if (
                count * area < 35
                or count < 0.08 * initial
                or count > 1.6 * last.sum()
                or votes[pick] < 0.15 * min(last.sum(), count)
            ):
                break
            # Fill only a bounded neighbourhood of this newly observed core.
            add = (
                (_distance(selected, syx) <= 2)
                & (sm > -5)
                & (sm < level + 20)
                & (depth > 1)
                & (dist < 10)
                & np.isin(labels[k][sl], (0, competitor, *prior_pair))
            )
            add &= ~default[k][sl].astype(bool)
            if not add.any():
                break
            ratio = float(add.sum() / last_core_area) if last_core_area is not None else 1.0
            shape, score, _, _ = _fit_surface(
                fitted, add, volume[k], np.array([sy.start, sx.start]), syx, ratio
            )
            intersection = np.count_nonzero(shape & add)
            # Both the CT core and the observed outer edge have to support this plane.
            if score > -0.42 or intersection < 0.35 * min(shape.sum(), add.sum()):
                break
            # Leave one native-pixel margin at the estimated outer boundary.
            accepted = ndi.binary_erosion(shape) & ~default[k][sl].astype(bool)
            accepted &= np.isin(labels[k][sl], (0, competitor, *prior_pair))
            if accepted.any():
                accepted &= ~_unsupported_low_attenuation(volume[k][sl], area)
            if not accepted.any():
                break
            plane = np.zeros_like(now)
            plane[sl] = accepted
            answer.append((k, plane))
            fitted = shape
            last_core_area = int(add.sum())
            last = selected
        if answer:
            break
    return answer
