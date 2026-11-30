"""Local reappearance of a separated, shrinking capsular lobe supported by earlier ipsilateral CT."""

import numpy as np
from scipy import ndimage as ndi

MIN_RETAINED_CONTRAST = 0.53


def terminal_branch_additions(
    volume, result, organ_labels, kidney_id, spacing_yx, sz, occupied=None
):
    if kidney_id not in (2, 3):
        return []
    lobe_labels = (2, 24) if kidney_id == 2 else (3, 23)
    pixel_spacing = np.asarray(spacing_yx, float)
    area = float(np.prod(pixel_spacing))
    current = np.asarray(result)
    present = np.flatnonzero(current.any(axis=(1, 2)))
    if len(present) < 4 or not 0 < sz <= 5.01 or (pixel_spacing <= 0).any():
        return []
    additions = []
    neighbors = np.ones((3, 3), bool)
    # A second ipsilateral component or a slender connection must disappear before
    # the remaining, already accepted renal cross-section ends. Never append a new slice.
    for z in present[-3:]:
        if z < 2 or (occupied is not None and occupied[z]):
            continue
        now, previous, older = (current[index] != 0 for index in (z, z - 1, z - 2))
        if not now.any() or not previous.any() or not older.any():
            continue
        to_current = ndi.distance_transform_edt(~now, sampling=pixel_spacing)
        lost_labels, lost_count = ndi.label(previous & (to_current > 4), structure=neighbors)
        if lost_count == 0:
            continue
        add = np.zeros_like(now)
        for component_id, box in enumerate(ndi.find_objects(lost_labels), 1):
            pad = np.ceil(7 / pixel_spacing).astype(int)
            if any(
                sl.start < p or sl.stop + p > limit
                for sl, p, limit in zip(box, pad, now.shape, strict=True)
            ):
                continue
            region = tuple(slice(sl.start - p, sl.stop + p) for sl, p in zip(box, pad, strict=True))
            lost_branch = lost_labels[region] == component_id
            size = lost_branch.sum()
            if not 30 <= size * area <= 1600:
                continue
            perimeter = lost_branch ^ ndi.binary_erosion(lost_branch)
            attached = perimeter & ndi.binary_dilation(
                previous[region] & ~lost_branch, structure=neighbors
            )
            if (
                attached.sum() > 0.25 * perimeter.sum()
                or np.median(to_current[region][lost_branch]) < 8
            ):
                continue
            past_model = np.isin(organ_labels[z - 1][region], lobe_labels)
            confirming = older[region] & np.isin(organ_labels[z - 2][region], lobe_labels)
            if (
                np.count_nonzero(lost_branch & past_model) < 0.55 * size
                or np.count_nonzero(lost_branch & confirming) < 0.70 * size
            ):
                continue
            current_hu = volume[z][region].astype(np.float32)
            previous_hu = volume[z - 1][region]
            if not np.isfinite(current_hu).all() or not np.isfinite(previous_hu[lost_branch]).all():
                continue
            footprint = ndi.distance_transform_edt(~lost_branch, sampling=pixel_spacing)
            shell = (footprint > 2) & (footprint <= 5) & ~previous[region] & ~now[region]
            if shell.sum() * area < 15:
                continue
            fat_shell = shell & (current_hu >= -180) & (current_hu <= -30)
            if fat_shell.sum() < 0.45 * shell.sum():
                continue
            background_hu = np.median(current_hu[fat_shell])
            branch_hu = np.median(previous_hu[lost_branch & past_model])
            if not 50 <= branch_hu - background_hu <= 260:
                continue
            smooth_hu = ndi.gaussian_filter(current_hu, 0.9 / pixel_spacing)
            # Only fill tissue with a substantial retained contrast above native
            # pericapsular fat, at positions backed by both prior source planes.
            inside = (footprint <= 1) & ndi.binary_dilation(confirming, structure=neighbors)
            mask = (
                inside
                & (smooth_hu >= background_hu + MIN_RETAINED_CONTRAST * (branch_hu - background_hu))
                & (smooth_hu <= branch_hu + 28)
                & ~now[region]
            )
            mask &= np.isin(organ_labels[z][region], (0, *lobe_labels))
            components, index = ndi.label(mask, structure=neighbors)
            for candidate_id in range(1, index + 1):
                candidate = components == candidate_id
                if (
                    not 12 <= candidate.sum() * area <= 0.80 * size * area
                    or (candidate & lost_branch).sum() < 0.85 * candidate.sum()
                ):
                    continue
                ring = (
                    ndi.binary_dilation(candidate, structure=neighbors, iterations=2)
                    & ~candidate
                    & ~now[region]
                )
                if (
                    not ring.any()
                    or np.median(smooth_hu[candidate]) - np.median(smooth_hu[ring]) < 16
                ):
                    continue
                if np.median(previous_hu[candidate]) - np.median(current_hu[candidate]) < 10:
                    continue
                add[region] |= candidate
        if add.any():
            additions.append((int(z), add))
    return additions
