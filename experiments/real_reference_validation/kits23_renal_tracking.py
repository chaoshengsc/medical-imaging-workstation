"""Recompute renal tracking development metrics from the three existing KiTS23 cases."""

import argparse
import csv
import time
from pathlib import Path

import nibabel as nib
import numpy as np
from kits23_single_slice import CASES, native_lps, split_reference
from scipy import ndimage

from workstation_ui.renal_tracking import track_renal_seed


def evaluate_case(case_dir, fractions):
    image = nib.load(case_dir / 'imaging.nii.gz')
    labels = nib.load(case_dir / 'segmentation.nii.gz')
    if image.shape != labels.shape:
        raise ValueError('CT and reference shape mismatch')
    np.testing.assert_allclose(image.affine, labels.affine, rtol=0, atol=1e-5)
    ct, affine = native_lps(image)
    ref, ref_affine = native_lps(labels)
    np.testing.assert_allclose(affine, ref_affine, rtol=0, atol=1e-5)
    if not set(np.unique(ref)) <= {0, 1, 2, 3}:
        raise ValueError('Unexpected KiTS23 reference labels')
    split = split_reference(ref)
    voxel_ml = abs(np.linalg.det(affine[:3, :3])) / 1000
    for side, ipsilateral, opposite in (
        ('right', slice(None, split), slice(split, None)),
        ('left', slice(split, None), slice(None, split)),
    ):
        truth = ref[:, :, ipsilateral] != 0
        counts = np.count_nonzero(truth, axis=(1, 2))
        occupied = np.flatnonzero(counts)
        for fraction in fractions:
            index = int(occupied[round((len(occupied) - 1) * fraction)])
            components, _ = ndimage.label(truth[index])
            main = 1 + np.argmax(np.bincount(components.ravel())[1:])
            working = np.zeros(ct.shape, np.uint8)
            working[index, :, ipsilateral] = (components == main).astype(np.uint8) * 255
            start = time.monotonic()
            # The tracker receives only native CT, one painted mask, its slice and source geometry.
            prediction = track_renal_seed(ct, working, index, affine=affine)
            seconds = time.monotonic() - start
            np.testing.assert_array_equal(prediction[index], working[index])
            del working
            predicted = np.count_nonzero(prediction, axis=(1, 2))
            overlap = np.count_nonzero((prediction[:, :, ipsilateral] != 0) & truth, axis=(1, 2))
            out_of_range = counts == 0
            tp = int(overlap.sum() - overlap[index])
            n_pred = int(predicted.sum() - predicted[index])
            n_ref = int(counts.sum() - counts[index])
            predicted_layers = np.flatnonzero(predicted)
            yield {
                'case': case_dir.name, 'side': side, 'fraction': fraction,
                'seed_slice': index + 1, 'hit_layers': int(np.count_nonzero(overlap)), 'ref_layers': len(occupied),
                'nonseed_tp': tp, 'nonseed_fp': n_pred - tp, 'nonseed_fn': n_ref - tp,
                'nonseed_dice': 2 * tp / (n_ref + n_pred), 'nonseed_recall': tp / n_ref,
                'nonseed_precision': tp / max(1, n_pred), 'nonseed_fp_ml': (n_pred - tp) * voxel_ml,
                'extra_layers': int(np.count_nonzero(predicted[out_of_range])),
                'extra_voxels': int(predicted[out_of_range].sum()),
                'predicted_first': int(predicted_layers[0] + 1), 'predicted_last': int(predicted_layers[-1] + 1),
                'reference_first': int(occupied[0] + 1), 'reference_last': int(occupied[-1] + 1),
                'opposite_voxels': int(np.count_nonzero((prediction[:, :, opposite] != 0) & (ref[:, :, opposite] != 0))),
                'elapsed_s': seconds,
            }
            del prediction


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cache', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--fractions', nargs='+', type=float, default=[0.5, 0.25, 0.75], choices=[0.5, 0.25, 0.75])
    args = parser.parse_args()
    with args.output.open('x', newline='') as stream:
        writer = None
        for case in CASES:
            for row in evaluate_case(args.cache / case, args.fractions):
                if writer is None:
                    writer = csv.DictWriter(stream, row.keys())
                    writer.writeheader()
                writer.writerow(row)
                stream.flush()
                print(case, row['side'], row['fraction'], row['hit_layers'], '/', row['ref_layers'],
                      'Dice', round(row['nonseed_dice'], 4), 'extra', row['extra_layers'],
                      'opposite', row['opposite_voxels'], flush=True)


if __name__ == '__main__':
    main()
