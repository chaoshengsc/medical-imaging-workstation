"""Independent synthetic native-CT control for a renal end abutting nonrenal tissue.

Run from the repository root with PYTHONPATH=. and the workstation environment.
No patient image, pretrained model, manual label file or tuning artifact is read.
"""
import hashlib
import json
from pathlib import Path

import numpy as np

from workstation_ui.object_tools import (
    _PropagationSlices, _renal_candidate_indices, _renal_optional_preview,
)
from workstation_ui.renal_refinement import fuse_renal_arrays
from workstation_ui.renal_terminal_texture import terminal_texture_additions


def synthetic_case(spacing=(1., 1.)):
    y, x = np.ogrid[:148, :152]
    y, x = (y - 70) * spacing[0], (x - 76) * spacing[1]
    radial = y**2 + x**2
    labels = np.full((17, 148, 152), 5, np.uint8)
    proposal = np.zeros_like(labels)
    ct = np.full(labels.shape, 88, dtype=np.float32)
    for k, radius in enumerate((25, 25, 25, 25, 13, 13, 13, 12, 10, 7)):
        renal = radial < radius**2
        labels[k, renal] = 2
        proposal[k, renal] = 17
    for k, radius in enumerate((11, 10, 9, 6, 3), start=7):
        ct[k, (x + 7)**2 + y**2 <= radius**2] = 135
        ct[k, (radial < 7**2) & (x >= 0)] = 66
    return ct, proposal, labels


def run():
    results = []
    for spacing in ((1., 1.), (.9, 1.1), (1.1, .9)):
        ct, initial, labels = synthetic_case(spacing)
        affine = np.diag([*spacing[::-1], 5., 1.])
        for seed in (2, 4, 7, 9):
            working = np.zeros_like(initial)
            working[seed] = initial[seed]
            optional = []
            fused, info = fuse_renal_arrays(
                working, initial, seed, labels, affine, volume=ct, optional_cap_planes=optional,
            )
            assert info["used_prior"]
            assert np.array_equal(working[seed], fused[seed])
            occupied = working.any(axis=(1, 2))
            overlays, optional_levels = _renal_optional_preview(fused, occupied, optional, label=17)
            included = fused.any(axis=(1, 2)) & ~occupied
            selection = _PropagationSlices(included, optional_levels)
            selection.update(included)
            native_indices = _renal_candidate_indices(fused, included, overlays)
            plane_size = int(np.prod(initial.shape[1:]))
            default_external = int((native_indices >= 10 * plane_size).sum())
            assert default_external == 0
            direct = terminal_texture_additions(ct, initial, labels, 2, spacing, 5., occupied)
            proposed = sum(np.count_nonzero(plane) for k, plane in direct)
            offered = sum(np.count_nonzero(plane) for k, plane in optional if k >= 10)
            if spacing == (1., 1.):
                assert proposed == offered == 205
            if offered:
                selection.checked[10] = True
            selection.update(included)
            explicit = _renal_candidate_indices(fused, included, overlays)
            explicit_external = int((explicit >= 10 * plane_size).sum())
            assert explicit_external == offered
            results.append(dict(spacing_yx_mm=spacing, seed_z0=seed,
                                kernel_proposed_nonrenal=int(proposed),
                                default_added_nonrenal=default_external,
                                manually_selected_added_nonrenal=explicit_external))
    ct, initial, labels = synthetic_case()
    neutral = np.zeros(len(ct), dtype=bool)
    controls = {}
    def check(name, image, proposal, organs, blocked, kidney=2, step=5.):
        candidates = terminal_texture_additions(image, proposal, organs, kidney, (1, 1), step, blocked)
        count = int(sum(np.count_nonzero(m) for k, m in candidates))
        assert count == 0, (name, count)
        controls[name] = count
    blocked = neutral.copy()
    blocked[10] = True
    check("manual_barrier", ct, initial, labels, blocked)
    check("other_kidney", ct, initial, labels, neutral, kidney=3)
    check("distal_acquisition_ends", ct[:13], initial[:13], labels[:13], neutral[:13])
    check("cropped_lateral_context", ct[:, :, 62:], initial[:, :, 62:], labels[:, :, 62:], neutral)
    check("constant_liver", np.full_like(ct, 88), initial, labels, neutral)
    check("multi_mm_gap", ct, initial, labels, neutral, step=8.)
    damaged = ct.copy()
    damaged[11, 70, 76] = np.nan
    check("invalid_native_fov", damaged, initial, labels, neutral)
    dense = ct.copy()
    dense[10] = 400
    check("bone_instead_of_soft_tissue", dense, initial, labels, neutral)
    hashes = {file: hashlib.sha256(Path("workstation_ui", file).read_bytes()).hexdigest()
              for file in ("renal_refinement.py", "renal_terminal_texture.py", "object_tools.py")}
    return dict(product_sources=hashes, synthetic_cases=results, safety_controls=controls,
                reference_definition="The right kidney ends on native index 9. The marked near-terminal raised and lowered HU signals above it are assigned to liver in the known synthetic geometry. All distances in mm, the axial spacing is 5 mm.")


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, indent=2))
