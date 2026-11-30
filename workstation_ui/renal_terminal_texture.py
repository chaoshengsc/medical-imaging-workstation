"""Source-CT evidence for a tapering right renal mass next to the liver.

Inputs are coregistered native axial arrays, ordered inferior to superior by
the caller. The result consists of additions on previously empty planes.
"""
import numpy as np
from scipy import ndimage as ndi


_NEIGHBORS = np.ones((3, 3), dtype=bool)


def _right_kidney(plane):
    return (plane == 2) | (plane == 24)


def _distance(mask, spacing):
    return ndi.distance_transform_edt(~mask, sampling=spacing)


def _hepatic_switch(volume, proposal, labels, tip, spacing, slice_mm):
    """Find a connected renal footprint abruptly retagged as liver despite stable HU."""
    area = float(np.prod(spacing))
    for k in range(max(2, tip - int(45 / slice_mm)), tip - 1):
        previous = _right_kidney(labels[k - 1])
        if not previous.any() or _right_kidney(labels[k]).sum() >= 0.34 * previous.sum():
            continue
        footprint = _right_kidney(labels[k - 2]) & previous & (proposal[k - 1] != 0)
        if footprint.sum() * area < 850:
            continue
        parts, count = ndi.label(footprint & (labels[k] == 5), structure=_NEIGHBORS)
        if not count:
            continue
        sizes = np.bincount(parts.ravel())[1:]
        largest = int(sizes.argmax()) + 1
        if sizes[largest - 1] * area < 650 or sizes[largest - 1] < 0.45 * footprint.sum():
            continue
        switched = parts == largest
        intensities = [np.median(volume[j, switched]) for j in range(k - 2, k + 1)]
        if np.isfinite(intensities).all() and np.ptp(intensities) <= 22:
            return switched
    return None


def terminal_texture_additions(volume, proposal, labels, kidney, spacing_yx, slice_mm, blocked):
    """Follow two distinct native-tissue signals at most two adjacent planes (10 mm)."""
    spacing = np.asarray(spacing_yx, dtype=float)
    if (kidney != 2 or volume.ndim != 3 or proposal.shape != volume.shape
            or labels.shape != volume.shape or np.shape(blocked) != (len(volume),)
            or spacing.shape != (2,) or not np.isfinite(spacing).all() or (spacing <= 0).any()
            or not 0 < slice_mm <= 5.01):
        return ()
    levels = np.flatnonzero(proposal.any(axis=(1, 2)))
    if not len(levels):
        return ()
    tip = int(levels[-1])
    if tip < 4 or tip + 5 >= len(volume) or np.any(blocked[tip + 1:tip + 3]):
        return ()
    last = _right_kidney(labels[tip])
    area = float(spacing.prod())
    if last.sum() * area < 130 or np.count_nonzero(last & (proposal[tip] != 0)) < 0.7 * last.sum():
        return ()
    areas = [_right_kidney(labels[k]).sum() for k in range(tip - 2, tip + 1)]
    if not (areas[1] < areas[0] and areas[2] < 0.8 * areas[1]):
        return ()
    if any(_right_kidney(plane).any() for plane in labels[tip + 1:]):
        return ()
    switched = _hepatic_switch(volume, proposal, labels, tip, spacing, slice_mm)
    if switched is None:
        return ()

    y, x = np.nonzero(last)
    low = np.array([y.min(), x.min()]) - np.ceil(36 / spacing).astype(int)
    high = np.array([y.max(), x.max()]) + np.ceil(36 / spacing).astype(int) + 1
    if np.any(low < 0) or np.any(high > last.shape):
        return ()
    box = tuple(slice(a, b) for a, b in zip(low, high))
    hu = volume[(slice(tip - 2, tip + 6), *box)].astype(np.float32)
    if not np.isfinite(hu).all():
        return ()
    organs = labels[(slice(tip - 2, tip + 6), *box)]
    smooth = np.stack([ndi.gaussian_filter(frame, 1.6 / spacing) for frame in hu])
    reference = np.median(smooth[5:], axis=0)
    stable_liver = ((organs[5:] == 5).sum(axis=0) >= 2) & (reference > 50) & (reference < 140)
    stable_liver &= np.ptp(smooth[5:], axis=0) <= 35
    source = last[box]
    if not switched[box].any():
        return ()
    switch_distance = _distance(switched[box], spacing)
    radius = np.clip(2 * np.sqrt(source.sum() * area / np.pi), 15, 26)
    neighborhood = stable_liver & (_distance(source, spacing) < radius) & (switch_distance < 28)
    # This core is inside the last indisputable renal outline and is darker
    # than the subsequent liver on both preceding CT sections.
    core = ndi.binary_erosion(source) & stable_liver
    core &= (smooth[1] < reference - 4) & (smooth[2] < reference - 4)
    if core.sum() * area < 45:
        return ()

    previous = None
    additions = []
    for j in range(5):
        k = tip - 2 + j
        valid = np.isin(organs[j], (0, 2, 5, 24)) & (hu[j] > -35) & (hu[j] < 220)
        # Suppress both the bone itself and its partial-volume edge.
        if (hu[j] > 250).any():
            valid &= _distance(hu[j] > 250, spacing) > 2
        delta = smooth[j] - reference
        ridge = neighborhood & valid & (smooth[j] > 45) & (smooth[j] < 150) & (delta > 9)
        if j == 4:
            ridge &= switch_distance < 3.5
        parts, count = ndi.label(ridge, structure=_NEIGHBORS)
        sizes = np.bincount(parts.ravel(), minlength=count + 1)
        if previous is None:
            overlaps = np.bincount(parts[_right_kidney(organs[j])], minlength=count + 1)
            keep = (sizes * area >= 55) & (overlaps * area >= 9)
        else:
            overlaps = np.bincount(parts[_distance(previous, spacing) < 3.5], minlength=count + 1)
            keep = (sizes * area >= 6) & (overlaps >= 0.45 * sizes)
        keep[0] = False
        current = keep[parts]
        size = int(current.sum())
        if j <= 2:
            if size * area < (55 if j == 2 else 45):
                return ()
        else:
            if size * area < 8 or size > 0.85 * previous.sum():
                break
            if np.count_nonzero(current & (switch_distance < 3.5)) * area < 8:
                break
            if np.percentile(delta[current], 90) < 12:
                break
            selected = current.copy()
            if j == 3:
                # Continue the darker renal tissue only where the new section
                # actually has resolved soft tissue with independent contrast.
                dark = core & valid & (smooth[j] > 8) & (delta < -6)
                dark &= _distance(smooth[j] <= 0, spacing) > 1
                if dark.sum() * area < 35:
                    break
                selected |= dark
            plane = np.zeros_like(last)
            plane[box] = selected
            additions.append((k, plane))
        previous = current
    return tuple(additions)
