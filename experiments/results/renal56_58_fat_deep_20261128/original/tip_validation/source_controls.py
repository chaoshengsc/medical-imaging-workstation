"""Known-shape perturbations of a disclosed native CT. Expected counts are checked in-process."""
import json
import sys
from pathlib import Path

import numpy as np


def main():
    directory = Path(__file__).resolve().parent
    root = next(p.parent for p in directory.parents if p.name == "experiments")
    sys.path[:0] = [str(directory.parent), str(root)]
    import paired_replay as audit
    from workstation_ui.renal_terminal_texture import terminal_texture_additions
    from workstation_ui.renal_tracking import propose_renal_with_reference

    ct, truth, labels, affine, split, sides, _, scorer = audit.load_case(92)
    own = slice(None, split)
    valid = np.flatnonzero((truth[:, :, own] != 0).any(axis=(1, 2)))
    z = int(valid[round((len(valid)-1) * 0.5)])
    seed = scorer.seed_plane(truth[:, :, own] != 0, z, ct.shape, own)
    result = propose_renal_with_reference(ct, seed, z, affine=affine, organ_labels=labels)
    spacing = np.diag(affine)[:3]
    tip = int(np.flatnonzero(result.mask.any(axis=(1,2)))[-1])
    y, x = np.nonzero(np.isin(labels[tip], (2, 24)))
    margin = np.ceil(75 / spacing[1::-1]).astype(int)
    lo = np.maximum((y.min(),x.min())-margin, 0)
    hi = np.minimum((y.max(),x.max())+margin+1, ct.shape[1:])
    box = (slice(None), slice(lo[0], hi[0]), slice(lo[1], hi[1]))
    image = ct[box].copy()
    organs = labels[box]
    full = result.mask[box]
    blocked = seed.any(axis=(1,2))
    dy, dx = np.indices(image.shape[1:])-np.array([int(y.mean()-lo[0]),int(x.mean()-lo[1])])[:,None,None]
    radial = np.hypot(dy*spacing[1],dx*spacing[0])
    records = {}

    def probe(name, v=image, m=full, l=organs, b=blocked, side=2, syx=spacing[1::-1]):
        found = terminal_texture_additions(v,m,l,side,syx,spacing[2],b)
        records[name] = [[k+1,int(a.sum())] for k,a in found]
        if name != "measured_source":
            assert not found, name

    probe("measured_source")
    assert [k for k,n in records["measured_source"]] == [tip+2,tip+3]
    probe("left_renal_object",side=3)
    for i in (1,2):
        occupied=blocked.copy()
        occupied[tip+i]=True
        probe(f"manual_on_proposed_plane_{i}",b=occupied)
    probe("truncated_at_first_optional_plane",image[:tip+2],full[:tip+2],organs[:tip+2],blocked[:tip+2])
    probe("only_two_superior_reference_slices",image[:tip+5],full[:tip+5],organs[:tip+5],blocked[:tip+5])
    probe("cropped_through_inplane_context",image[:,:,int(x.min()-lo[1]-1):],
          full[:,:,int(x.min()-lo[1]-1):],organs[:,:,int(x.min()-lo[1]-1):])
    probe("invalid_inplane_spacing",syx=[0,spacing[0]])
    v=image.astype(np.float32)
    v[tip+1,int(y.mean()-lo[0]),int(x.mean()-lo[1])]=np.nan
    probe("nonfinite_ct",v)
    v=image.copy()
    v[tip+1:tip+6]=85
    probe("homogeneous_superior_liver",v)
    v[tip+1][radial < 2] = 165
    probe("isolated_enhancing_point_after_kidney",v)
    v[tip+1][radial < 8] = 750
    probe("cortical_bone_after_kidney",v)
    v[tip+1]=np.round(85+0.35*dx).astype(v.dtype)
    probe("smooth_liver_edge_gradient",v)
    (directory/"controls.json").write_text(json.dumps(records,indent=2)+"\n")
    print({k:len(a) for k,a in records.items()})


if __name__ == "__main__":
    main()
