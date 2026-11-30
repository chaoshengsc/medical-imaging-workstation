"""Describe remaining false positives on frozen original-grid C3 masks; no inference."""
import argparse
import csv
import hashlib
import io
import json
from pathlib import Path

import numpy as np
from scipy import ndimage as ndi

from experiments.real_reference_validation.holdout.c3_pair import inspect_pair
from experiments.results.real_reference_poles_deep_20261128.holdout.score_c3_deep import regions
from experiments.results.renal56_58_fat_deep_20261128.holdout.fat_depth5mm import distance
from workstation_ui.object_masks import _valid_hu_samples


HERE = Path(__file__).resolve().parent
BASE = HERE.parents[1]
CACHED = BASE.parents[1] / ".seg3d_cache" / BASE.name / "holdout"
GROUPS = [(Path("fat_v12_284") / g) for g in ("first_five", "second_five")] + [Path("fat_support_294_313")]
EIGHT = np.ones((3, 3), bool)


def save_or_verify(name, rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, rows[0].keys(), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    payload = stream.getvalue().encode("utf-8")
    path = HERE / name
    if path.exists():
        if path.read_bytes() != payload:
            raise ValueError(f"Existing evidence differs from replay: {name}")
        return
    with path.open("xb") as output:
        output.write(payload)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def audit(subject, entry, folder, previous, frozen):
    source = CACHED / folder / "c3" / entry["cache_case"]
    assert {n: sha(source / n) for n in entry["source_digests"]} == entry["source_digests"]
    _, series, gt, tag, sp, err, tag_err = inspect_pair(source)
    assert err < .001 and tag_err < .06 and np.array_equal(tag == 5, gt)
    ds = series.datasets[0]
    hu = series.volume[0]
    valid = _valid_hu_samples(hu, ds)
    predicted = []
    for pred_dir in (previous, frozen):
        with np.load(pred_dir / f"{subject}.npz", allow_pickle=False) as data:
            assert str(data["image_sha256"]) == entry["source_digests"]["image.dcm"]
            np.testing.assert_array_equal(data["source_affine"], series.affine)
            predicted.append(data["soft"])
    old, new = predicted
    assert np.array_equal(old, new)
    deep = regions(hu, valid, sp)["deep"]
    manual_dist = ndi.distance_transform_edt(~gt, sampling=sp)
    exterior_dist = distance(hu, valid, sp)
    tissue, n = ndi.label(valid & (hu > -500), structure=EIGHT)
    body_id = np.bincount(tissue.ravel(), minlength=n + 1)[1:].argmax() + 1
    body = tissue == body_id
    fp = new & ~gt
    tp = new & gt
    fn = ~new & gt
    error = deep & fp
    far = error & (manual_dist > 3)
    lab, _ = ndi.label(far, structure=EIGHT)
    counts = np.bincount(lab.ravel())[1:]
    ids = np.argsort(counts)[::-1]
    components = []
    for index in ids:
        mask = lab == index + 1
        yy, xx = np.where(mask)
        # Anatomical localization is separately visually checked for representative cases.
        components.append(dict(subject=subject, pixels=len(xx), x_min=int(xx.min()),
                               x_max=int(xx.max()), y_min=int(yy.min()), y_max=int(yy.max()),
                               center_x=round(float(xx.mean()), 1), center_y=round(float(yy.mean()), 1),
                               median_HU=round(float(np.median(hu[mask])), 1),
                               min_distance_to_manual_mm=round(float(manual_dist[mask].min()), 2),
                               min_distance_to_exterior_mm=round(float(exterior_dist[mask].min()), 2),
                               tag1_pixels=int((mask & (tag == 1)).sum())))
    values = dict(subject=subject, all_tp=int(tp.sum()), all_fp=int(fp.sum()), all_fn=int(fn.sum()),
                  previous_true_lost=int((old & gt & ~new).sum()), all_fn_above_minus30=int((fn & (hu > -30)).sum()),
                  all_fn_within_minus190_to_minus30=int((fn & (hu >= -190) & (hu <= -30)).sum()),
                  deep_fp=int(error.sum()), within_1mm=int((error & (manual_dist <= 1)).sum()),
                  between_1_and_3mm=int((error & (manual_dist > 1) & (manual_dist <= 3)).sum()),
                  over_3mm=int(far.sum()), exterior_ge5mm=int((error & (exterior_dist >= 5)).sum()),
                  far_and_exterior_ge5mm=int((far & (exterior_dist >= 5)).sum()),
                  detached_deep_fp=int((error & ~body).sum()), far_tag1=int((far & (tag == 1)).sum()),
                  far_eight_connected_components=len(counts), largest_far_component=int(counts.max(initial=0)),
                  far_same_integer_hu_as_subject_true_fat=int((far & np.isin(hu, np.unique(hu[tp]))).sum()))
    assert values["deep_fp"] == values["within_1mm"] + values["between_1_and_3mm"] + values["over_3mm"]
    return values, components, (hu, gt, error, far)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--figure", type=Path, help="Optional original-image contact sheet in the ignored cache")
    args = parser.parse_args()
    rows = []
    details = []
    selected = {}
    for folder in GROUPS:
        results = BASE / "holdout" / folder
        release = json.loads((results / "fat_release.json").read_text())
        assert release["packages"]["candidate"]["workstation_ui/object_masks.py"] == "04fc5c0afd6a9511eca409d3272b828bbf09bd4fe1dd61b32268526a845e3410"
        path = results / "fat_native_geometry.json"
        assert sha(path) == release["native_geometry_sha256"]
        conf = json.loads((results / "fat_native_cold_receipt.json").read_text())
        expected = {row["public_id"]: row["regions"] for row in conf["patients"]}
        for entry in json.loads(path.read_text())["patients"]:
            subject = entry["public_case"]
            row, components, images = audit(subject, entry, folder, Path(release["prediction_dirs"]["baseline"]),
                                           Path(release["prediction_dirs"]["candidate"]))
            r = expected[subject]
            assert row["all_tp"] == r["all"]["new_tp"] and row["all_fn"] == r["all"]["new_fn"]
            assert row["deep_fp"] == r["deep"]["new_fp"] and row["all_fp"] == r["all"]["new_fp"]
            rows.append(row)
            details.extend(components)
            if subject in (284, 288, 289, 290):
                selected[subject] = images, components
    for name, data in (("patient_counts.csv", rows), ("far_components.csv", details)):
        save_or_verify(name, data)
    if args.figure:
        from PIL import Image, ImageDraw
        sheet = Image.new("RGB", (900, 4 * 300), (255, 255, 255))
        draw = ImageDraw.Draw(sheet)
        for i, (subject, (images, comps)) in enumerate(selected.items()):
            hu, gt, error, far = images
            grey = np.uint8(np.clip((hu + 155) / 360, 0, 1)*255)
            rgb = np.stack([grey, grey, grey], axis=-1)
            overlay = rgb.copy()
            overlay[gt & ~ndi.binary_erosion(gt)] = [36, 180, 175]
            overlay[error & ~far] = [243, 174, 54]
            overlay[far] = [234, 29, 67]
            for col, a in enumerate((rgb, overlay)):
                tile = Image.fromarray(a).resize((270, 270))
                sheet.paste(tile, (col*280, 300*i+20))
            draw.text((5, i*300+3), f"{subject} native       reference border: green       deep FP: orange       >3mm away: red", fill="black")
            if comps:
                cx, cy = int(comps[0]["center_x"]), int(comps[0]["center_y"])
                roi=(cx-40,cy-40,cx+40,cy+40)
                for col, a in enumerate((rgb,overlay)):
                    tile=Image.fromarray(a).crop(roi).resize((158,158), resample=Image.Resampling.NEAREST)
                    sheet.paste(tile,(565 + 165*col,i*300+60))
                draw.text((565, i*300+30), f"Largest >3mm cluster: {comps[0]['pixels']} pixels. x={cx} y={cy}",fill="black")
        sheet.save(args.figure)


if __name__ == "__main__":
    main()
