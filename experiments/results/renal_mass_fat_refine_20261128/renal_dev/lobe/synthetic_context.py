import json
from pathlib import Path

import numpy as np
from renal_terminal_lobe_confirmed import terminal_branch_additions


def trial(kind):
    y, x = np.ogrid[:96, :118]
    center_x = 81 if kind != "cropped" else 113
    main = (x - 38) ** 2 + (y - 50) ** 2 <= 12**2
    lobe = (x - center_x) ** 2 + (y - 50) ** 2 <= 9**2
    soft = (x - center_x) ** 2 + (y - 50) ** 2 <= 5**2
    v = np.full((8, 96, 118), -95, np.float32)
    m = np.zeros(v.shape, bool)
    prior = np.zeros(v.shape, np.uint8)
    manual = np.zeros(8, bool)
    for k in range(1, 6):
        m[k][main] = True
        prior[k][main] = 2
        v[k][main] = 120
    for k in (2, 3, 4):
        m[k][lobe] = True
        prior[k][lobe] = 2
        v[k][lobe] = 55
    v[5][soft] = 8
    if kind == "no_current_lobe":
        v[5][soft] = -95
    if kind == "other_organ":
        prior[5][soft] = 1
    if kind == "other_side":
        prior[5][soft] = 3
    if kind == "no_earlier_support":
        prior[3][lobe] = 0
    if kind == "no_prior_anchor":
        prior[4][lobe] = 0
    if kind == "persistent_neighbor":
        v[5][soft] = 55
    if kind == "no_fat_ring":
        v[5][~soft] = 40
    if kind == "missing_entire_plane":
        m[5] = False
    if kind == "protected":
        manual[5] = True
    if kind == "unstable_input":
        v[5, 50, center_x] = np.nan
    dz = 6 if kind == "coarse" else 2.5
    if kind == "normal_parenchyma_taper":
        for k in (2, 3, 4):
            v[k][lobe] = 120
        v[5][soft] = 40
    if kind == "unoccupied_proximal_projection":
        m[2][lobe] = False
        prior[2][lobe] = 0
        v[2][lobe] = -95
    if kind in ("bright_competing_handoff", "single_bright_slice", "bright_without_organ_prior"):
        for k in ((6,) if kind == "single_bright_slice" else (6, 7)):
            v[k][lobe] = 115
            if kind != "bright_without_organ_prior":
                prior[k][lobe] = 1
    if kind == "truncated_distal_context":
        v, m, prior, manual = v[:7], m[:7], prior[:7], manual[:7]
    output = terminal_branch_additions(v, m, prior, 2, (1, 1), dz, manual)
    got = sum(np.count_nonzero(add) for _, add in output)
    if kind in ("stable_core", "single_bright_slice", "bright_without_organ_prior"):
        assert len(output) == 1 and output[0][0] == 5 and got > 25
        assert np.sum(output[0][1] & ~soft) == 0
    else:
        assert got == 0, (kind, got)
    return int(got)


labels = [
    "stable_core",
    "no_current_lobe",
    "other_organ",
    "other_side",
    "no_earlier_support",
    "no_prior_anchor",
    "persistent_neighbor",
    "no_fat_ring",
    "missing_entire_plane",
    "protected",
    "unstable_input",
    "coarse",
    "cropped",
]
labels += ["normal_parenchyma_taper", "unoccupied_proximal_projection", "bright_competing_handoff", "single_bright_slice", "bright_without_organ_prior", "truncated_distal_context"]
rows = {name: trial(name) for name in labels}
print(rows)
(Path(__file__).resolve().parent / "confirmed_synthetic.json").write_text(
    json.dumps(rows, indent=2) + "\n"
)
