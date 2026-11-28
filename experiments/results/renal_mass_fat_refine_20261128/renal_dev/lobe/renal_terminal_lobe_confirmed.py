"""Local reappearance of a separated, shrinking capsular lobe supported by earlier ipsilateral CT."""

import numpy as np
from scipy import ndimage as ndi


def _distinct_proximal_focus(volume, result, organ_labels, kidney, region, focus, z, pixel_area):
    """Confirm a separate less-enhancing focus against upstream ipsilateral parenchyma."""
    if z < 3:
        return False
    for k in (z - 2, z - 3):
        parenchyma = (organ_labels[k] == kidney) & (result[k] != 0)
        # Remove the local focus before estimating its independent renal background.
        parenchyma[region] = False
        parenchyma = ndi.binary_erosion(parenchyma)
        if np.count_nonzero(parenchyma) * pixel_area < 25:
            return False
        paired = (2, 24) if kidney == 2 else (3, 23)
        upstream = focus & (result[k][region] != 0) & np.isin(organ_labels[k][region], paired)
        if np.count_nonzero(upstream) * 2 < np.count_nonzero(focus):
            return False
        reference_hu = np.median(volume[k][parenchyma])
        focus_hu = np.median(volume[k][region][upstream])
        if not np.isfinite(reference_hu - focus_hu) or reference_hu - focus_hu < 25:
            return False
    return True


def _distal_competitor(volume, organ_labels, same_side, region, focus, z):
    """Veto a sustained handoff to brighter competing tissue at the same physical projection."""
    if z + 2 >= len(volume):
        return True
    here = np.median(volume[z][region][focus])
    proximal = np.median(volume[z - 2][region][focus])
    for k in (z + 1, z + 2):
        observed = volume[k][region][focus]
        labels = organ_labels[k][region][focus]
        if not np.isfinite(observed).all():
            return True
        competing = ~np.isin(labels, (0, *same_side))
        if np.count_nonzero(competing) * 2 < len(labels) or np.median(observed) < max(
            here + 40, proximal + 25
        ):
            return False
    return True


def terminal_branch_additions(
    volume, result, organ_labels, kidney_id, spacing_yx, sz, occupied=None
):
    if kidney_id not in (2, 3):
        return []
    lobe_labels = (2, 24) if kidney_id == 2 else (3, 23)
    syx = np.asarray(spacing_yx, float)
    area = float(np.prod(syx))
    current = np.asarray(result)
    present = np.flatnonzero(current.any(axis=(1, 2)))
    if len(present) < 4 or not 0 < sz <= 5.01 or (syx <= 0).any():
        return []
    all_add = []
    adjacent = np.ones((3, 3), bool)
    # A second ipsilateral component or a slender connection must disappear before
    # the remaining, already accepted renal cross-section ends. Never append a new slice.
    for z in present[-3:]:
        if z < 2 or (occupied is not None and occupied[z]):
            continue
        now, previous, older = (current[k] != 0 for k in (z, z - 1, z - 2))
        if not now.any() or not previous.any() or not older.any():
            continue
        to_current = ndi.distance_transform_edt(~now, sampling=syx)
        lab, n = ndi.label(previous & (to_current > 4), structure=adjacent)
        if n == 0:
            continue
        add = np.zeros_like(now)
        for j, box in enumerate(ndi.find_objects(lab), 1):
            pad = np.ceil(7 / syx).astype(int)
            if any(
                sl.start < p or sl.stop + p > limit
                for sl, p, limit in zip(box, pad, now.shape, strict=False)
            ):
                continue
            region = tuple(
                slice(max(0, sl.start - p), min(limit, sl.stop + p))
                for sl, p, limit in zip(box, pad, now.shape, strict=False)
            )
            m = lab[region] == j
            size = m.sum()
            if not 30 <= size * area <= 1600:
                continue
            per = m ^ ndi.binary_erosion(m)
            join = per & ndi.binary_dilation(previous[region] & ~m, structure=adjacent)
            if join.sum() > 0.25 * per.sum() or np.median(to_current[region][m]) < 8:
                continue
            past_model = np.isin(organ_labels[z - 1][region], lobe_labels)
            confirming = older[region] & np.isin(organ_labels[z - 2][region], lobe_labels)
            if (
                np.count_nonzero(m & past_model) < 0.55 * size
                or np.count_nonzero(m & confirming) < 0.70 * size
            ):
                continue
            u = volume[z][region].astype(np.float32)
            old = volume[z - 1][region]
            if not np.isfinite(u).all() or not np.isfinite(old[m]).all():
                continue
            footprint = ndi.distance_transform_edt(~m, sampling=syx)
            shell = (footprint > 2) & (footprint <= 5) & ~previous[region] & ~now[region]
            if shell.sum() * area < 15:
                continue
            fat_shell = shell & (u >= -180) & (u <= -30)
            if fat_shell.sum() < 0.45 * shell.sum():
                continue
            low = np.median(u[fat_shell])
            high = np.median(old[m & past_model])
            if not 50 <= high - low <= 260:
                continue
            sm = ndi.gaussian_filter(u, 0.9 / syx)
            # Only fill tissue with a substantial retained contrast above native
            # pericapsular fat, at positions backed by both prior source planes.
            inside = (footprint <= 1) & ndi.binary_dilation(confirming, structure=adjacent)
            mask = inside & (sm >= low + 0.53 * (high - low)) & (sm <= high + 28) & ~now[region]
            mask &= np.isin(organ_labels[z][region], (0, *lobe_labels))
            components, k = ndi.label(mask, structure=adjacent)
            for q in range(1, k + 1):
                comp = components == q
                if (
                    not 12 <= comp.sum() * area <= 0.80 * size * area
                    or (comp & m).sum() < 0.85 * comp.sum()
                ):
                    continue
                ring = (
                    ndi.binary_dilation(comp, structure=adjacent, iterations=2)
                    & ~comp
                    & ~now[region]
                )
                if not ring.any() or np.median(sm[comp]) - np.median(sm[ring]) < 16:
                    continue
                if np.median(old[comp]) - np.median(u[comp]) < 10:
                    continue
                if not _distinct_proximal_focus(
                    volume, current, organ_labels, kidney_id, region, comp, z, area
                ):
                    continue
                if _distal_competitor(volume, organ_labels, lobe_labels, region, comp, z):
                    continue
                add[region] |= comp
        if add.any():
            all_add.append((int(z), add))
    return all_add
