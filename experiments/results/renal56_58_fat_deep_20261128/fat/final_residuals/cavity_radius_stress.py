"""Post-hoc stress test of broadening the 1.5 mm pericavitary exclusion."""
import json
from pathlib import Path

import numpy as np
from scipy import ndimage as ndi

from audit import BASE, CACHED, GROUPS, save_or_verify, inspect_pair, _valid_hu_samples


def main():
    rows = []
    for folder in GROUPS:
        results = BASE / "holdout" / folder
        release = json.loads((results / "fat_release.json").read_text())
        entries = json.loads((results / "fat_native_geometry.json").read_text())["patients"]
        for entry in entries:
            subject = entry["public_case"]
            source = CACHED / folder / "c3" / entry["cache_case"]
            _, series, gt, _, spacing, _, _ = inspect_pair(source)
            hu = series.volume[0]
            valid = _valid_hu_samples(hu, series.datasets[0])
            airlabels, _ = ndi.label(valid & (hu < -600))
            border = np.unique(np.r_[airlabels[0], airlabels[-1], airlabels[:, 0], airlabels[:, -1]])
            internal = (airlabels > 0) & ~np.isin(airlabels, border)
            d_all = ndi.distance_transform_edt(~(airlabels > 0), sampling=spacing)
            d_internal = ndi.distance_transform_edt(~internal, sampling=spacing) if internal.any() else np.full(hu.shape, np.inf)
            far = ndi.distance_transform_edt(~gt, sampling=spacing) > 3
            with np.load(Path(release["prediction_dirs"]["candidate"]) / f"{subject}.npz", allow_pickle=False) as data:
                np.testing.assert_array_equal(data["source_affine"], series.affine)
                assert str(data["image_sha256"]) == entry["source_digests"]["image.dcm"]
                pred = data["soft"]
            fn_hu = hu[gt & ~pred]
            for radius in (2.0, 2.5, 3.0):
                extra = pred & (d_all > 1.5) & (d_internal <= radius)
                rows.append(dict(subject=subject, radius_mm=radius,
                                 additional_reference_fat_lost=int((extra & gt).sum()),
                                 additional_false_positive_removed=int((extra & ~gt).sum()),
                                 additional_far_false_positive_removed=int((extra & ~gt & far).sum()),
                                 original_fn_median_hu=float(np.median(fn_hu)) if fn_hu.size else ""))
    save_or_verify("cavity_radius_stress.csv", rows)


if __name__ == "__main__":
    main()
