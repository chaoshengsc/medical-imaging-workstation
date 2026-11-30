"""Whole-fusion control for a persistent enhancing nodule inside a tapering renal mass.

Run under the workstation environment from the repository root with PYTHONPATH=.
The native CT and source-space truth are drawn analytically, not read from patient files.
An explicitly supplied guard module allows a frozen former candidate to be compared.
"""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import numpy as np

import workstation_ui
from workstation_ui.renal_refinement import fuse_renal_arrays


def synthetic_case(hu, radius_mm):
    y, x = np.ogrid[:118, :152]
    cortex = (y - 46)**2 + (x - 58)**2 <= 12**2
    liver = (y >= 18) & (y <= 100) & (x >= 55) & (x <= 139)
    focus = (x - 84)**2 + (y - 60)**2 <= radius_mm**2
    shape = (33, 118, 152)
    labels = np.zeros(shape, np.uint8)
    labels[:, liver] = 5
    volume = np.full(shape, -75, dtype=np.float32)
    volume[:, liver] = 120
    tracking = np.zeros(shape, np.uint8)
    seed = 13
    for k in range(len(volume)):
        squared_radius = 21**2 * max(0., 1 - ((k - seed) / 11)**2)
        lobe = (((y - 59)/1.02)**2 + (x - 77)**2 <= squared_radius) & (squared_radius > 0)
        if 3 <= k <= 22:
            labels[k, cortex] = 2
            volume[k, cortex] = 85
        volume[k, lobe & liver] = 41
        if 3 <= k <= 21:
            tracking[k, cortex | lobe] = 17
        if 18 <= k <= 28:
            tracking[k, liver & ((y - 59)**2 + (x - 83)**2 <= 29**2)] = 17
        if k == seed:
            tracking[k] = 0
            tracking[k, lobe] = 17
        if 7 <= k <= 27:
            volume[k, focus] = hu
    working = np.zeros_like(tracking)
    working[seed] = tracking[seed]
    assert np.all(working[seed, focus] == 17)
    return volume, tracking, working, labels, seed, focus


def run(path):
    spec = importlib.util.spec_from_file_location("workstation_ui.renal_hypodense_lobe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules[spec.name] = module
    workstation_ui.renal_hypodense_lobe = module
    results = []
    for hu in (185, 120):
        for radius in (4, 5, 7):
            volume, tracking, working, labels, seed, focus = synthetic_case(hu, radius)
            fused, evidence = fuse_renal_arrays(working, tracking, seed, labels,
                                                np.diag([1., 1., 5., 1.]), volume=volume)
            assert np.array_equal(fused[seed], working[seed])
            removed = (tracking[23:28] != 0) & (fused[23:28] == 0)
            removed_focus = int((removed & focus).sum())
            results.append(dict(radius_mm=radius, focus_hu=hu, slice_area_mm2=int(focus.sum()),
                                used_attached_lobe=bool(evidence.get("ct_attached_low_density_lobe_z0")),
                                removed_focus_voxels_distal_5=removed_focus,
                                total_removed_distal_5=int(removed.sum())))
    controls = []
    for radius, hu, scenario in (
        (3., 185., "persistent"), (3.25, 185., "persistent"),
        (5., 40., "persistent"), (5., 185., "isolated"),
        (5., 185., "disconnected"), (5., 185., "mild_noise"),
    ):
        volume, tracking, working, labels, seed, focus = synthetic_case(hu, radius)
        if scenario in ("isolated", "disconnected"):
            # Restore hepatic reference signal on the intermediate native axial planes.
            # A new liver vessel on the distal planes is a false projection of the seed.
            volume[14:, focus] = 120
            if scenario == "isolated":
                volume[25, focus] = 185
            else:
                volume[23:28, focus] = 185
        if scenario == "mild_noise":
            rng = np.random.default_rng(480)
            volume[:, focus] += rng.normal(0., 2., (len(volume), focus.sum()))
        fused, evidence = fuse_renal_arrays(working, tracking, seed, labels,
                                            np.diag([1., 1., 5., 1.]), volume=volume)
        assert np.array_equal(fused[seed], working[seed])
        removed = (tracking[23:28] != 0) & (fused[23:28] == 0)
        controls.append(dict(radius_mm=radius, persistent_hu=hu, scenario=scenario,
                             area_mm2=int(focus.sum()), removed_focal_voxels=int((removed & focus).sum()),
                             retained_focal_voxels=int(np.count_nonzero((fused[23:28] != 0) & focus)),
                             removed_nonfocal_voxels=int((removed & ~focus).sum())))
    return dict(sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                focus_source="Synthetic enhancing nodule visible inside the hand-drawn seed and continuous on local candidate; liver is 120 HU. For 185 HU the focus is true tissue. For 120 HU the region is indistinguishable from liver and counts are geometric overlap only.",
                cases=results, controls=controls)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--guard", type=Path, default=Path("workstation_ui/renal_hypodense_lobe.py"))
    args = parser.parse_args()
    print(json.dumps(run(args.guard), indent=2))
