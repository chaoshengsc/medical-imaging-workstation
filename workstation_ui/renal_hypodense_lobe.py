"""Resolve a bulky renal mass erroneously labelled as the adjacent homogeneous solid organ."""

import numpy as np
from scipy import ndimage as ndi


def _has_native_attachment(found, renal, image, adjacent, reference, spacing):
    """Require a soft-tissue interface of finite width between the lobe and ipsilateral kidney."""
    if not renal.any():
        return False
    distance, nearest = ndi.distance_transform_edt(~renal, sampling=spacing, return_indices=True)
    y, x = np.where(found & (distance <= 13))
    area = float(np.prod(spacing))
    if len(y) * area < 20:
        return False
    ky, kx = nearest[:, y, x]
    length = distance[y, x]
    # Sample native acquired voxels at least twice per smallest in-plane pixel.
    # A short line directly joining the two tissues cannot take a detour around a fat cleft.
    steps = max(1, int(np.ceil(2 * length.max() / min(spacing))))
    connected = np.ones(len(y), bool)
    traversed_liver = np.zeros(len(y), float)
    for t in np.linspace(0, 1, steps + 1):
        iy = np.rint(y + t * (ky - y)).astype(int)
        ix = np.rint(x + t * (kx - x)).astype(int)
        hu = image[iy, ix]
        connected &= np.isfinite(hu) & (hu > -25) & (hu < 350)
        # Being attached through a substantial stretch of normal neighbouring organ
        # is insufficient even when that stretch contains no gas or macroscopic fat.
        normal = adjacent[iy, ix] & (np.abs(hu.astype(float) - reference) <= 12)
        traversed_liver += normal * length / steps
    connected &= traversed_liver <= 3
    if np.count_nonzero(connected) * area < 20:
        return False
    # A single cortical endpoint reached by many converging rays is not a broad interface.
    sites = np.unique(np.column_stack((ky[connected], kx[connected])), axis=0)
    return len(sites) >= 3 and np.linalg.norm(np.ptp(sites, axis=0) * spacing) >= 3


def _pick_lobe(core, local, renal, manual_z, spacing, native, adjacent, references):
    dz, sy, sx = spacing
    px = sy * sx
    labels, count = ndi.label(core)
    sizes = np.bincount(labels.ravel())
    winners = []
    boxes = ndi.find_objects(labels, max_label=count)
    for i in np.flatnonzero(sizes[1:] * px * dz >= 6000) + 1:
        slot = boxes[i - 1]
        found = labels[slot] == i
        profile = found.sum(axis=(1, 2))
        planes = np.flatnonzero(profile * px >= 70)
        if not len(planes) or len(planes) * dz < 18 or profile.max() * px < 240:
            continue
        lc = local[slot]
        rc = renal[slot]
        contact = (found & lc).sum(axis=(1, 2))
        # The tumour branch must be tied to the manual path, even if the manual
        # section fell below its appearance. A neighbouring incidental liver focus cannot establish this link.
        near_manual = np.abs(np.arange(len(found)) + slot[0].start - manual_z) * dz
        recognized = (contact * px >= 45) & (contact >= 0.10 * profile) & (near_manual <= 32)
        if recognized.sum() < 2:
            continue
        previous = None
        attached = False
        for j in np.flatnonzero(recognized):
            k = j + slot[0].start
            plane = (k, *slot[1:])
            if _has_native_attachment(
                found[j], rc[j], native[plane], adjacent[plane], references[k], (sy, sx)
            ):
                if previous == k - 1:
                    attached = True
                    break
                previous = k
        if not attached:
            continue
        score = contact[recognized].sum() * px
        winners.append((score, i))
    if not winners:
        return None
    winners.sort(reverse=True)
    if len(winners) > 1 and winners[1][0] > 0.40 * winners[0][0]:
        return None
    return labels == winners[0][1]


def _supported_removals(changes, old, seed, seed_index, box, images, adjacent, references, pixel_area, native=None, source=None):
    """Require the proposed removal itself to have changed from the manually observed tissue."""
    for k, replacement in changes:
        j = k - box[0].start
        removed = old[j] & (replacement[box[1:]] == 0)
        if not removed.any():
            continue
        lower, upper = sorted((seed_index, j))
        continuous = seed & np.all(old[lower:upper + 1], axis=0)
        linked = removed & continuous
        adjacent_slices = [i for i in (j - 1, j + 1) if 0 <= i < len(images) and i != seed_index]
        if native is not None and adjacent_slices and linked.any():
            # Restore only an enhancing native component connected to the manual
            # section. Segment before intersecting the proposed cut so that a
            # partially clipped nodule is measured at its actual native area.
            manual_hu = native[seed_index].astype(np.float32)
            def enhancing(i):
                plane = native[i].astype(np.float32)
                return (np.abs(plane - manual_hu) <= 10) & (plane > references[i] + 15)
            # A later vessel can reappear at the same coordinate after normal
            # liver has replaced the manual focus. Every intervening native
            # plane must still distinguish this tissue from its local organ.
            threshold = np.asarray(references[lower:upper + 1])[:, None, None] + 15
            enhanced_path = np.all(native[lower:upper + 1] > threshold, axis=0)
            protected = continuous & enhanced_path & enhancing(j)
            protected &= np.logical_or.reduce([enhancing(i) for i in adjacent_slices])
            labels, count = ndi.label(protected)
            if count:
                area = np.bincount(labels.ravel()) * pixel_area
                keep = linked & (labels != 0) & (area[labels] >= 32)
                replacement[box[1:]][keep] = source[j][keep]
                removed &= ~keep
                linked &= ~keep
                if not removed.any():
                    continue
        # Localized tissue that remains distinct and continuous with the manual
        # section must not be hidden by the behaviour of the rest of the lobe.
        if linked.any() and adjacent_slices:
            manual = images[seed_index]
            def still_present(i):
                return (np.abs(images[i] - manual) <= 10) & (np.abs(images[i] - references[i]) > 15)
            stable = linked & still_present(j)
            if native is not None:
                stable &= (images[j] < references[j] - 15) | enhanced_path
            stable &= np.logical_or.reduce([still_present(i) for i in adjacent_slices])
            parts, count = ndi.label(stable)
            if count and np.bincount(parts.ravel())[1:].max() * pixel_area >= 32:
                return False
        if removed.sum() * pixel_area < 16:
            continue
        manual = images[seed_index][removed]
        manual_reference = references[seed_index]
        anchored = linked[removed]
        outside_hand = ~seed[removed]

        def independent_tissue_evidence(i):
            current = images[i][removed]
            current_normal = adjacent[i][removed] & (np.abs(current - references[i]) <= 16)
            original_normal = adjacent[seed_index][removed] & (np.abs(manual - manual_reference) <= 16)
            gone = current < -45
            replaced = current_normal & (current - manual >= 12)
            background = outside_hand & (original_normal | (manual < -45))
            return gone | (replaced & anchored) | (background & current_normal)

        evidenced = independent_tissue_evidence(j)
        if adjacent_slices:
            reproducible = evidenced & np.logical_or.reduce(
                [independent_tissue_evidence(i) for i in adjacent_slices]
            )
            if np.mean(reproducible) >= .75:
                continue
        if not adjacent_slices or not anchored.any() or np.mean(anchored) < .25:
            return False
        manual_hu = manual[anchored]
        manual_separation = np.median(np.abs(manual_hu - manual_reference))

        def changed_into_neighbor(i):
            present = images[i][linked]
            separation = np.median(np.abs(present - references[i]))
            return (
                np.mean(adjacent[i][linked]) >= .40 and np.median(present - manual_hu) >= 12
                and separation <= 16 and manual_separation - separation >= 10
            )

        if not changed_into_neighbor(j) or not any(changed_into_neighbor(i) for i in adjacent_slices):
            return False
    return True


def dark_renal_lobe(volume, working, local, labels, z, affine, *, kidney=None, progress=None):
    """Return sparse default plane replacements; input/local/other marked planes remain immutable."""
    boundary = working.any(axis=(1, 2))
    if not boundary[z]:
        return ()
    dxyz = np.linalg.norm(affine[:3, :3], axis=0)
    sx, sy, dz = dxyz
    syx = np.array([sy, sx])
    px = sx * sy
    seed = working[z] != 0
    fg = local != 0
    indices = np.flatnonzero(fg.any(axis=(1, 2)))
    lo = max(0, z - int(110 / dz))
    hi = min(len(local), z + int(175 / dz) + 1)
    below = np.flatnonzero(boundary[:z])
    above = np.flatnonzero(boundary[z + 1 :])
    if len(below):
        lo = max(lo, below[-1] + 1)
    if len(above):
        hi = min(hi, z + 1 + above[0])
    if hi - lo < 5:
        return ()
    if kidney is None:
        from workstation_ui.renal_refinement import _side_for_unmatched_seed

        kidney = _side_for_unmatched_seed(labels, local, [k for k in indices if lo <= k < hi], px)
    if kidney not in (2, 3):
        return ()
    organ = 5 if kidney == 2 else 1
    in_seed = np.count_nonzero((labels[z] == kidney) & seed)
    if in_seed >= 0.45 * seed.sum():
        return ()
    ty, tx = np.nonzero(fg[lo:hi].any(axis=0))
    # A short local path can run up just one side of a large lobe. Sample at
    # least a seed radius beyond it; then reject truly truncated native regions.
    radius = np.sqrt(seed.sum() * px / np.pi)
    p = np.ceil(max(34, 16 + 1.25 * radius) / syx).astype(int)
    if not len(ty):
        return ()
    box = (
        slice(lo, hi),
        slice(max(0, ty.min() - p[0]), min(local.shape[1], ty.max() + p[0] + 1)),
        slice(max(0, tx.min() - p[1]), min(local.shape[2], tx.max() + p[1] + 1)),
    )
    named = labels[box]
    adj = named == organ
    renal = np.isin(named, (kidney, 24 if kidney == 2 else 23))
    if np.max(np.sum(adj & fg[box], axis=(1, 2))) * px < 220:
        return ()
    # Healthy surrounding organ has its own CT distribution sampled on the calibrated source.
    sampled = volume[::3, ::4, ::4][labels[::3, ::4, ::4] == organ]
    if sampled.size < 400:
        return ()
    population = float(np.percentile(sampled, 60))
    if not 35 <= population <= 180:
        return ()
    images = []
    hard = []
    references = []
    for j, plane in enumerate(volume[box]):
        if progress:
            progress(j + lo)
        sm = ndi.gaussian_filter(plane.astype(np.float32), 1.6 / syx)
        images.append(sm)
        interior = ndi.distance_transform_edt(adj[j], sampling=syx) > 2.4
        outside = interior & ~fg[box][j]
        ref = float(np.median(sm[outside])) if outside.sum() * px >= 80 else population
        ref = float(np.clip(ref, population - 12, population + 12))
        references.append(ref)
        hard.append(interior & (sm < ref - 19) & (sm > -23))
    h = np.array(hard)
    im = np.array(images)
    witness = _pick_lobe(h, fg[box], renal, z - lo, (dz, sy, sx), volume[box], adj, references)
    if witness is None:
        return ()
    # A single 3D component can join a different hepatic lesion via a very thin transient connection.
    # Track only transverse tissue continuing from an observed plane touching the local path.
    weighted = np.sum(witness & fg[box], axis=(1, 2))
    middle = int(np.argmax(weighted))
    chosen = np.zeros_like(witness)
    for direction in (-1, 1):
        previous = None
        for j in range(middle, -1 if direction < 0 else len(witness), direction):
            parts, n = ndi.label(witness[j])
            if not n:
                break
            if previous is None:
                anchor = fg[box][j]
            else:
                anchor = ndi.distance_transform_edt(~previous, sampling=syx) <= 2
            hits = np.bincount(parts[anchor], minlength=n + 1)
            hits[0] = 0
            win = hits.argmax()
            if not win:
                break
            current = parts == win
            if previous is not None and (
                hits[win] < 0.25 * current.sum() or hits[win] < 0.035 * previous.sum()
            ):
                break
            chosen[j] = current
            previous = current
    witness = chosen
    areas = witness.sum(axis=(1, 2))
    peak = areas.max()
    # Reject narrow boundary bands and tubular vascular structures.
    if (
        max(
            ndi.distance_transform_edt(witness[j], sampling=syx).max()
            for j in np.flatnonzero(areas >= 0.60 * peak)
        )
        < 10
    ):
        return ()
    substantial = np.flatnonzero(areas * px >= 30)
    if len(substantial) < 3:
        return ()
    first, last = substantial[0], substantial[-1]
    if (
        first == 0
        or last == len(witness) - 1
        or np.any(witness[:, (0, -1), :])
        or np.any(witness[:, :, (0, -1)])
    ):
        return ()
    # A still-open or abruptly clipped branch must not establish a terminal stop.
    if last + 1 >= len(witness) or areas[last] > 0.43 * peak:
        return ()
    branch = []
    for j in range(first, last + 1):
        core = witness[j]
        if core.sum() * px < 8:
            branch.append(np.zeros_like(core))
            continue
        ref = references[j]
        d = ndi.distance_transform_edt(~core, sampling=syx)
        max_dist = min(21, max(5, np.sqrt(core.sum() * px / np.pi) * 0.75))
        tissue = (im[j] < ref - 10) & (im[j] > -32) & (d < max_dist)
        # Remove one-pixel straits into normal soft tissue or the air/tissue transition.
        er = ndi.distance_transform_edt(tissue, sampling=syx) > 1.6
        reached = ndi.binary_propagation(core & er, mask=er)
        native = (ndi.distance_transform_edt(~reached, sampling=syx) <= 1.7) & tissue
        native |= core
        native = ndi.binary_fill_holes(native)
        native &= ~np.isin(named[j], (3, 23) if kidney == 2 else (2, 24))
        branch.append(native)
    # The terminal low-density lobe should blend into surrounding parenchyma
    # on its distal sections. Use that local background for partial-volume edges.
    if last + 2 < len(im) and len(branch) > 2:
        lower = branch[-2]
        tip = branch[-1]
        dist = ndi.distance_transform_edt(~tip, sampling=syx)
        prior_dist = ndi.distance_transform_edt(~lower, sampling=syx)
        distal_ref = np.median(im[last + 1 : min(len(im), last + 4)], axis=0)
        delta = distal_ref - im[last]
        sustained = (distal_ref - im[last - 1]) > 15
        shell = (dist <= 3.0) & (prior_dist < 2.5) & (delta > 14) & sustained & (im[last] > -18)
        branch[-1] = ndi.binary_propagation(tip, mask=tip | shell)
        following = branch[-1]
        old_radius = np.sqrt(lower.sum() * px / np.pi)
        tip_radius = np.sqrt(following.sum() * px / np.pi)
        if tip_radius >= 6 and old_radius > tip_radius:
            outer = ndi.distance_transform_edt(~following, sampling=syx)
            fair_width = max(1.6 * dz, old_radius - tip_radius, 0.45 * tip_radius)
            branch[-2] = lower & (outer <= fair_width)
    peak_section = max(x.sum() for x in branch)
    changes = []
    old = fg[box]
    for i, section in enumerate(branch):
        j = first + i
        k = lo + j
        if not section.any() or k == z:
            continue
        raw = old[j]
        # When the existing image-guided outline already encompasses the visible mass,
        # it caps the CT refinement; add a lobe only to a demonstrably incomplete local path.
        covered = np.count_nonzero(section & raw) / max(1, section.sum())
        merged = raw.copy() if covered >= 0.78 else raw | section
        if (
            j > np.argmax(areas)
            and section.sum() < 0.65 * peak_section
            and section.sum() < 0.90 * max(1, raw.sum())
        ):
            # As the low-density lobe contracts, keep only local tissue contiguous with
            # the independently visible mass or actual ipsilateral renal cortex.
            dist = ndi.distance_transform_edt(~section, sampling=syx)
            near = dist < 3.0
            if renal[j].any():
                near |= ndi.distance_transform_edt(~renal[j], sampling=syx) < 3
            merged = (section & merged) | (raw & near)
        if np.array_equal(merged, raw):
            continue
        out = local[k].copy()
        out[box[1:]] = merged.astype(np.uint8) * working[z].max()
        changes.append((k, out))
    # Shrinking lesion ends with loss of localized CT contrast. Suppress a still-large
    # propagation into homogeneous liver only where no substantial renal evidence remains.
    if lo + last >= z:
        for j in range(last + 1, len(witness)):
            k = j + lo
            raw = old[j]
            if not raw.any():
                break
            if (
                np.count_nonzero(raw & adj[j]) < 0.55 * raw.sum()
                or np.count_nonzero(raw & renal[j]) * px > 45
            ):
                break
            changes.append((k, np.zeros_like(local[k])))
    # Recheck only newly added tissue. Preserve genuine lobulations whenever
    # the neighboring acquired profiles or the lesion's local CT texture agree.
    changed = dict(changes)
    signed = {}

    def distance_at(j):
        if j not in signed:
            selected = changed.get(j + lo)
            mask = selected[box[1:]] != 0 if selected is not None else old[j]
            signed[j] = ndi.distance_transform_edt(mask, sampling=syx) - ndi.distance_transform_edt(
                ~mask, sampling=syx
            )
        return signed[j]

    for j in range(first + 2, last - 1):
        k = j + lo
        if k not in changed:
            continue
        result = changed[k][box[1:]]
        additions = (result != 0) & ~old[j]
        if not additions.any():
            continue
        unsupported = (distance_at(j - 1) + distance_at(j + 1) < -5) & (
            distance_at(j - 2) + distance_at(j + 2) < -5
        )
        strong_interior = distance_at(j) > 9
        if not strong_interior.any():
            continue
        reference = np.median(im[j][strong_interior])
        noise = max(8, 1.4826 * np.median(np.abs(im[j][strong_interior] - reference)))
        native_match = np.sum(np.abs(im[j - 2 : j + 3] - reference) < 2 * noise, axis=0)
        different_organ = ~np.isin(named[j], (0, organ, kidney, 24 if kidney == 2 else 23))
        far = ndi.distance_transform_edt(~adj[j], sampling=syx) > 6
        unsupported_ct = (
            (named[j] == 0) & far & (native_match < 2) & (np.abs(im[j] - reference) > 1.5 * noise)
        )
        result[additions & unsupported & (different_organ | unsupported_ct)] = 0
        remaining = result != 0
        ties = remaining & (old[j] | witness[j])
        supported = ndi.binary_propagation(ties, mask=remaining)
        result[~supported] = 0
    if not _supported_removals(
        changes, old, seed[box[1:]], z - lo, box, im, adj, references, px, native=volume[box], source=local[box]
    ):
        return ()
    return tuple(changes)
