"""Reproduce the two renal-branch margin controls without patient data or model inference."""

import argparse
import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import scipy
from scipy import ndimage as ndi

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))

from workstation_ui import renal_terminal_branch as branch
from workstation_ui import renal_tracking as tracking

FIRST, SECOND = 17, 18
AFFINE = np.diag([0.7, 0.7, 4.0, 1.0])
RNG_SEED = 73


def synthetic_input(visible_margin, *, ongoing_response=False):
    """Make a known eccentric renal branch beside a non-renal structure."""
    shape = (26, 150, 180)
    y, x = np.indices(shape[1:])
    rng = np.random.default_rng(RNG_SEED)
    working = np.zeros(shape, dtype=np.uint8)
    local = np.zeros_like(working)
    organs = np.zeros_like(working)
    target = np.zeros(shape, dtype=bool)
    hu = np.zeros(shape, dtype=np.float32)
    radii = [
        0,
        4,
        9,
        16,
        23,
        28,
        30,
        31,
        32,
        32,
        32,
        30,
        27,
        22,
        18,
        13,
        9,
        5,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
    ]
    for z, radius in enumerate(radii):
        mass = (y - (67 - 0.35 * max(z - 9, 0))) ** 2 + (x - 72) ** 2 < radius**2
        kidney = ((y - 88) ** 2 + (x - 105) ** 2 < max(0, 20 - max(z - 10, 0) * 2) ** 2) & (z <= 15)
        neighbor = ((y - 68) ** 2 + (x - 78) ** 2 < 39**2) & (z >= 13)
        opposite = (y - 84) ** 2 + (x - 152) ** 2 < 10**2
        organs[z, neighbor] = 5
        organs[z, kidney] = 2
        organs[z, opposite] = 3
        if z < 11:
            organs[z, mass] = 2
        elif z < 15:
            departing = (y - 76) ** 2 + (x - 88) ** 2 < max(0, 32 - (z - 10) * 5) ** 2
            organs[z, mass & departing] = 2
        organs[z, mass & (organs[z] != 2)] = 0
        target[z] = mass | kidney
        local[z, mass | kidney | neighbor] = 17
        hu[z] = -79
        hu[z, neighbor] = 137
        hu[z, kidney] = 148
        hu[z, mass] = 88 + 8 * np.cos(z)
        hu[z] += rng.normal(0, 7, shape[1:])
    seed = 7
    working[seed, target[seed]] = 17
    square_distance = (y - 58) ** 2 + (x - 70) ** 2
    patch_area = square_distance < 26**2
    hu[15:18, patch_area] = 95
    hu[18, patch_area] = 95
    hu[18, square_distance < 8**2] = 122
    hu[19, patch_area] = 95
    hu[19, square_distance < 9**2] = 162
    hu[20, patch_area] = 172 if ongoing_response else 86
    organs[17, square_distance < 23**2] = 0
    organs[18, patch_area] = 5
    organs[18, square_distance < 6**2] = 0
    target[17] = square_distance < 9**2
    target[18] = square_distance < 8**2
    if visible_margin:
        leading_tissue = (square_distance < 13**2) & (y < 58)
        for z in (15, 16, 17):
            hu[z, patch_area & (y < 58) & ~leading_tissue] = 53
        target[17] |= leading_tissue
    return hu, working, local, seed, organs, target


def _no_margin(volume, labels, k, phase_step, center, radius, syx, first, second, prior):
    return first, {}


# Frozen ablation from the product module before the outer-border evidence check.
def _unguarded_margin(volume, labels, k, phase_step, center, radius, syx, first, second, prior):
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
    out = first.copy()
    out[sl] |= add
    return out, {"extra_mm2": round(float(area), 2), "motion_mm": round(float(travelled), 2)}


def counts(mask, reference):
    foreground = mask != 0
    return dict(
        voxels=int(foreground.sum()),
        tp=int((foreground & reference).sum()),
        fp=int((foreground & ~reference).sum()),
        fn=int((~foreground & reference).sum()),
    )


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run():
    cases = {}
    for name, visible in (("uniform_leading_margin", False), ("visible_leading_margin", True)):
        hu, working, local, z, labels, truth = synthetic_input(visible)
        before = working.copy()
        masks = {}
        evidence = {}
        for variant, function in (
            ("branch_only", _no_margin),
            ("unguarded_margin", _unguarded_margin),
            ("production", branch._proximal_tissue_margin),
        ):
            optional = []
            with patch.object(branch, "_proximal_tissue_margin", function):
                proposal, info = tracking.fuse_renal_arrays(
                    working, local, z, labels, AFFINE, volume=hu, optional_cap_planes=optional
                )
            assert tuple(info["ct_branch_default_z0"]) == (FIRST, SECOND) and not optional
            np.testing.assert_array_equal(working, before)
            np.testing.assert_array_equal(proposal[z], before[z])
            assert not proposal[SECOND + 1 :].any()
            masks[variant] = proposal
            evidence[variant] = {
                "first": counts(proposal[FIRST], truth[FIRST]),
                "second": counts(proposal[SECOND], truth[SECOND]),
                "optional_z0": list(info["ct_branch_optional_z0"]),
                "default_branch_z0": list(info["ct_branch_default_z0"]),
            }
        base = masks["branch_only"]
        changes = {}
        for variant in ("unguarded_margin", "production"):
            difference = (masks[variant][FIRST] != 0) & (base[FIRST] == 0)
            assert (masks[variant][FIRST][base[FIRST] != 0] == base[FIRST][base[FIRST] != 0]).all()
            np.testing.assert_array_equal(masks[variant][SECOND], base[SECOND])
            changes[variant] = {
                "added_tp": int((difference & truth[FIRST]).sum()),
                "added_fp": int((difference & ~truth[FIRST]).sum()),
            }
        expected = {"added_tp": 37, "added_fp": 0} if visible else {"added_tp": 0, "added_fp": 0}
        assert changes["production"] == expected, changes
        if visible:
            assert changes["unguarded_margin"] == expected
        else:
            assert changes["unguarded_margin"] == {"added_tp": 0, "added_fp": 73}
        cases[name] = {"variants": evidence, "first_margin_changes_vs_branch_only": changes}
    return {
        "data": "deterministic synthetic CT; no patient images, reference files or model weights",
        "rng": "numpy.default_rng",
        "rng_seed": RNG_SEED,
        "numpy_version": np.__version__,
        "scipy_version": scipy.__version__,
        "shape_zyx": [26, 150, 180],
        "native_spacing_xyz_mm": [0.7, 0.7, 4.0],
        "manual_seed_z0": 7,
        "native_endpoint_z0": [FIRST, SECOND],
        "script_sha256": digest(__file__),
        "production_file_sha256": {
            p: digest(ROOT / p)
            for p in (
                "workstation_ui/renal_tracking.py",
                "workstation_ui/renal_refinement.py",
                "workstation_ui/renal_terminal_branch.py",
            )
        },
        "cases": cases,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, help="Write a JSON receipt to this path.")
    args = parser.parse_args()
    result = json.dumps(run(), indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    else:
        print(result, end="")
