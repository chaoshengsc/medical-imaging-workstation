"""Native-grid CT controls for strong terminal contour refinement. No case data."""

import importlib.util
import json
import sys
from pathlib import Path

import numpy as np


def load(path):
    spec = importlib.util.spec_from_file_location("assessed_branch", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def stats(before, after, truth):
    return {
        name: int(m.sum())
        for name, m in (
            ("tp", after & truth),
            ("fp", after & ~truth),
            ("fn", ~after & truth),
            ("tp_gained", ~before & after & truth),
            ("tp_lost", before & ~after & truth),
            ("fp_removed", before & ~after & ~truth),
            ("fp_added", ~before & after & ~truth),
        )
    }


def fixture(spacing):
    yy, xx = np.indices((100, 114))
    y, x = yy * spacing[0], xx * spacing[1]

    def ellipse(cy, cx, ry, rx):
        return ((y - cy) / ry) ** 2 + ((x - cx) / rx) ** 2 <= 1

    first = ellipse(40, 41, 12, 10)
    second = ellipse(40, 41, 8, 7)
    old1 = (first & ~(x > 48)) | ellipse(39, 31, 4, 3)
    old2 = (second & ~(y > 46)) | ellipse(40, 48, 4, 3)
    tissue = np.stack((first, second))
    old = [old1, old2]
    ct = np.full((11, *yy.shape), 55, np.float32)
    ct[:5, first] = 92
    ct[4, first] = 89
    ct[5, second] = 119
    ct[6, second] = 141
    ct[7:, second] = 53
    return ct, np.zeros(ct.shape, np.uint8), tissue, old, np.array([40, 27]) / spacing


def main(path):
    module = load(path)
    refine = module._refine_branch_rims
    results = {}
    for s in ((0.75, 0.75), (1.15, 0.60)):
        spacing = np.asarray(s)
        ct, labels, truth, old, center = fixture(spacing)
        result = refine(ct, labels, 4, 1, center, spacing, old, 2, 1)
        metrics = [stats(b, a, t) for b, a, t in zip(old, result, truth, strict=True)]
        assert sum(r["tp_gained"] - r["tp_lost"] for r in metrics) > 0, metrics
        assert sum(r["fp_removed"] - r["fp_added"] for r in metrics) > 0, metrics
        results["positive_" + str(s)] = metrics
        # Reversing native acquisition order also reverses its directed search.
        reverse = refine(ct[::-1], labels[::-1], len(ct) - 1 - 4, -1, center, spacing, old, 2, 1)
        for a, b in zip(result, reverse, strict=True):
            np.testing.assert_array_equal(a, b)
        # The target image and paired masks transpose with physical row/column spacing.
        trans = refine(
            ct.transpose(0, 2, 1),
            labels.transpose(0, 2, 1),
            4,
            1,
            center[::-1],
            spacing[::-1],
            [v.T for v in old],
            2,
            1,
        )
        for a, b in zip(result, trans, strict=True):
            assert np.count_nonzero(a != b.T) / a.sum() < 0.015
        # A differing tissue immediately beside the false border can carry the same time course.
        # Marking it as the opposite organ excludes every proposed addition to that organ.
        near = [np.asarray(v) & ~np.asarray(b) for v, b in zip(result, old, strict=True)]
        assert any(v.any() for v in near)
        other = labels.copy()
        for j, n in enumerate(near):
            other[4 + j, n] = 3
        out = refine(ct, other, 4, 1, center, spacing, old, 2, 1)
        for prior, got, forbidden in zip(old, out, near, strict=True):
            assert not (got & ~prior & forbidden).any()
        flat = np.full_like(ct, 84)
        for j in range(len(flat)):
            flat[j] += 3 * j
        stable = refine(flat, labels, 4, 1, center, spacing, old, 2, 1)
        for a, b in zip(stable, old, strict=True):
            np.testing.assert_array_equal(a, b)
        # A strong local temporal event can coexist with a flat advancing sector.
        # Once the entire advancing half is uninformative, no frontal growth should occur.
        zz, yy, xx = np.indices(ct.shape)
        fixed = ct.copy()
        fixed[xx * spacing[1] > 43] = 92
        partial = refine(fixed, labels, 4, 1, center, spacing, old, 2, 1)
        front = xx[0] * spacing[1] > 48
        first_added = partial[0] & ~old[0]
        assert not (first_added & front).any(), (first_added & front).sum()
        for b, a in zip(
            old, refine(ct[:6], labels[:6], 4, 1, center, spacing, old, 2, 1), strict=True
        ):
            np.testing.assert_array_equal(a, b)
    return {
        "shape_controls": results,
        "reversed_source": True,
        "anisotropic": True,
        "opposite_lobe_additions": 0,
        "uniform_whole": "unchanged",
        "flat_advancing_face_additions": 0,
        "acquisition_edge": "unchanged",
    }


if __name__ == "__main__":
    print(json.dumps(main(Path(sys.argv[1])), indent=2))
