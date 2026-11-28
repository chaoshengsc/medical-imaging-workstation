"""Nonpatient renal mass and competing-organ controls on a native CT-like grid."""

import importlib.util
import json
import sys
from pathlib import Path

import numpy as np


def load(path):
    spec = importlib.util.spec_from_file_location("tested_refinement", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def scene():
    k, h, w = 18, 92, 140
    yy, xx = np.indices((h, w))

    def disk(cx, cy, r):
        return (xx - cx) ** 2 + (yy - cy) ** 2 <= r * r

    roi = disk(73, 46, 12)
    spleen = (yy >= 25) & (yy <= 65) & (xx >= 84) & (xx <= 133)
    side = disk(34, 46, 10)
    truth = np.zeros((k, h, w), bool)
    path = truth.copy()
    labs = np.zeros(truth.shape, np.uint8)
    ct = np.full(truth.shape, 35, np.float32)
    for z in range(k):
        radius = 13 if z <= 8 else max(0, 13 - 2 * (z - 8))
        if radius > 0:
            truth[z] = disk(73, 46, radius)
        path[z] = truth[z]
        if z >= 8:
            # A contacting solid organ has an independent part outside the tracker.
            captured = spleen & (xx <= min(122, 85 + 5 * (z - 8)))
            bridge = (xx >= 73) & (xx <= 85) & (np.abs(yy - 46) <= 4)
            path[z] |= captured | bridge
        if z > 2 and z < 8:
            labs[z, roi] = 3
        labs[z, spleen] = 1
        labs[z, side] = 2
        ct[z, truth[z]] = 100
        ct[z, spleen] = 125
    manual = np.zeros_like(labs)
    manual[2, truth[2]] = 17
    return ct, manual, path.astype(np.uint8) * 17, labs, truth, spleen


def applied(module, v, w, m, l, z):
    return module.fuse_renal_arrays(w, m, z, l, np.diag([0.8, 1.0, 4.0, 1.0]), volume=v)


def main(path):
    module = load(path)
    ct, w, local, labels, truth, spleen = scene()
    old = local != 0
    result, e = applied(module, ct, w, local, labels, 2)
    new = result != 0
    assert e["used_prior"] and e["ct_competing_organ_trim_z0"]
    assert ((old & ~truth).sum() - (new & ~truth).sum()) > 0.7 * (old & ~truth).sum()
    assert np.all(new[truth])
    assert not np.any(new & ~old)
    np.testing.assert_array_equal(result[2], w[2])
    # A bulky renal mass extends beyond the normal model. In the absence of real
    # organ takeover, failure of the manual/model overlap leaves all local tissue intact.
    blank = labels.copy()
    blank[blank == 1] = 0
    np.testing.assert_array_equal(applied(module, ct, w, local, blank, 2)[0], local)
    # Named competitor alone is insufficient if its CT inside and outside the path differs.
    wrong = ct.copy()
    wrong[old & (labels == 1)] = 30
    np.testing.assert_array_equal(applied(module, wrong, w, local, labels, 2)[0], local)
    isolated = labels.copy()
    isolated[10:][isolated[10:] == 1] = 0
    np.testing.assert_array_equal(applied(module, ct, w, local, isolated, 2)[0], local)
    # A misregistered/bilateral renal match cannot identify the side to constrain.
    ambiguous = labels.copy()
    for z in range(3, 8):
        ambiguous[z, 35:56, 67:73] = 2
    np.testing.assert_array_equal(applied(module, ct, w, local, ambiguous, 2)[0], local)
    # Reversed source order has the same thick-slice decision.
    reversed_result, _ = applied(module, ct[::-1], w[::-1], local[::-1], labels[::-1], len(ct) - 3)
    np.testing.assert_array_equal(reversed_result[::-1], result)
    # A second manual layer is an edit barrier, including beyond that layer.
    locked = w.copy()
    locked[9] = local[9]
    out, _ = applied(module, ct, locked, local, labels, 2)
    np.testing.assert_array_equal(out[9:], local[9:])

    def canceled(q):
        raise InterruptedError

    try:
        module.fuse_renal_arrays(
            w, local, 2, labels, np.diag([0.8, 1.0, 4.0, 1.0]), volume=ct, progress=canceled
        )
    except InterruptedError:
        pass
    else:
        raise AssertionError("progress cancellation ignored")
    return {
        "target_total": int(truth.sum()),
        "target_lost": int((truth & ~new).sum()),
        "old_fp": int((old & ~truth).sum()),
        "new_fp": int((new & ~truth).sum()),
        "uniformly_mismatched_ct": "unchanged",
        "model_missing_tumor": "unchanged",
        "bilaterally_ambiguous": "unchanged",
        "transient_wrong_label": "unchanged",
        "reversed_acquisition": "equal",
        "manual_barrier": "unchanged",
        "cancel": "propagated",
    }


if __name__ == "__main__":
    print(json.dumps(main(Path(sys.argv[1])), indent=2))
