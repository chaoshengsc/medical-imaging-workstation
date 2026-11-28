"""Replay the assisted GUI button on one additional public CT, keeping the real CPU worker."""

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import nibabel as nib
import numpy as np
import pydicom
from kits23_single_slice import native_lps
from pydicom.uid import generate_uid
from PySide6.QtCore import QSettings, QTimer
from PySide6.QtWidgets import QApplication, QCheckBox, QDialogButtonBox
from scipy import ndimage
from test_gui import _write_min_dcm

from main import MedicalViewer
from workstation_ui.object_tools import _RENAL_MODEL_PATH_SETTING, _verified_renal_model


def make_dicom(ct, affine, folder):
    folder.mkdir()
    study, series, frame = (generate_uid() for _ in range(3))
    sx, sy, sz = np.diag(affine)[:3]
    for index, plane in enumerate(ct):
        origin = (affine @ [0, 0, index, 1])[:3]
        stored = plane.astype(np.int16)
        np.testing.assert_array_equal(stored, plane)
        path = folder / f"{index:05}.dcm"
        _write_min_dcm(
            str(path),
            stored.shape,
            series,
            origin[2],
            index + 1,
            pid="PUBLIC_RENAL_GUI",
            ipp=origin,
            pixel_spacing=(sy, sx),
            pixels=stored,
            image_type=("DERIVED", "PRIMARY", "AXIAL"),
            rescale_type="HU",
            intercept=0,
            study_uid=study,
            for_uid=frame,
        )
        ds = pydicom.dcmread(path)
        ds.SliceThickness = str(float(sz))
        ds.save_as(path, enforce_file_format=True)


def score(mask, truth, seed_z):
    p = mask != 0
    intersections = np.sum(p & truth, axis=(1, 2))
    tp = int(intersections.sum() - intersections[seed_z])
    n_pred = int(p.sum() - p[seed_z].sum())
    n_true = int(truth.sum() - truth[seed_z].sum())
    covered = int(np.count_nonzero(intersections)) - 1
    reference = np.any(truth, axis=(1, 2))
    observed = np.any(p, axis=(1, 2))
    return {
        "nonseed_tp": tp,
        "nonseed_fp": n_pred - tp,
        "nonseed_fn": n_true - tp,
        "nonseed_dice": 2 * tp / (n_pred + n_true),
        "covered_nonseed": covered,
        "eligible_nonseed": int(reference.sum()) - 1,
        "extra_layers": int((observed & ~reference).sum()),
    }


def run(args):
    pre = json.loads(args.preflight.read_text())
    assert pre["case"] == args.case_dir.name and args.side == pre["side"]
    for name in ("imaging.nii.gz", "segmentation.nii.gz"):
        assert (
            hashlib.sha256((args.case_dir / name).read_bytes()).hexdigest()
            == pre["source_sha256"][name]
        )
    assert args.side in pre["reference_sides"]
    ct, affine = native_lps(nib.load(args.case_dir / "imaging.nii.gz"))
    labels, gt_affine = native_lps(nib.load(args.case_dir / "segmentation.nii.gz"))
    np.testing.assert_allclose(affine, gt_affine, rtol=0, atol=1e-5)
    np.testing.assert_allclose(affine, pre["affine_xyz_lps"], rtol=0, atol=1e-5)
    truth = labels != 0
    opposite = (
        slice(None, pre["split_sagittal_x"])
        if args.side == "left"
        else slice(pre["split_sagittal_x"], None)
    )
    truth[:, :, opposite] = False
    support = np.flatnonzero(truth.any(axis=(1, 2)))
    z = int(support[round(0.25 * (len(support) - 1))])
    components, _ = ndimage.label(truth[z])
    seed = components == np.argmax(np.bincount(components.ravel())[1:]) + 1
    assert z == pre["manual_slice_0based"] and seed.sum() == pre["largest_component_pixels"]
    assert not args.output.exists()
    real_settings = QSettings("MedicalImagingWorkstation", "AnnotationProjects")
    configured = real_settings.value(_RENAL_MODEL_PATH_SETTING, "", type=str)
    assert configured and _verified_renal_model(configured)
    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory(prefix="mui-assisted-kidney-") as temp:
        work = Path(temp)
        os.environ["MUI_PROJECT_SETTINGS_INI"] = str(work / "isolated.ini")
        settings = QSettings(str(work / "isolated.ini"), QSettings.IniFormat)
        settings.setValue(_RENAL_MODEL_PATH_SETTING, configured)
        settings.sync()
        make_dicom(ct, affine, work / "dicom")
        viewer = MedicalViewer(project_dir=str(work / "project"), autosave=False)
        # Prevent the unrelated automatic whole-CT job on open. The dedicated
        # renal button creates and runs its normal ONNX worker with no stubs.
        viewer._kickoff_ai = lambda: None
        try:
            viewer.load_data(str(work / "dicom"))
            viewer.show()
            app.processEvents()
            viewer.btn_new_lesion.click()
            viewer.slider_slice.setValue(z)
            doc, record, layer = viewer._object_context()
            np.testing.assert_allclose(record.source.affine, affine, rtol=0, atol=1e-5)
            np.testing.assert_array_equal(record.source.volume, ct)
            doc.edit_mask(record.source.series_uid, np.flatnonzero(seed) + z * seed.size, 255)
            viewer._sync_committed_edit()
            baseline = layer.mask.copy()
            button = viewer.btn_track_renal_with_model
            assert button.isEnabled() and viewer._renal_reference is None
            dialogs = []
            scores = {}
            original_preview = viewer._preview_volume

            def preview(*pos, **kw):
                assert kw["local_comparison"] is not None
                scores["local"] = score(kw["local_comparison"], truth, z)
                scores["assisted"] = score(pos[1], truth, z)

                def interact():
                    dialog = QApplication.activeModalWidget()
                    comparisons = [
                        box
                        for box in dialog.findChildren(QCheckBox)
                        if "紫" in box.text() or "purple" in box.text()
                    ]
                    if len(comparisons) != 1:
                        dialogs.append("missing local overlay")
                        dialog.reject()
                        return
                    comparisons[0].click()
                    dialogs.append(dialog.windowTitle())
                    dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Ok).click()

                QTimer.singleShot(0, interact)
                return original_preview(*pos, **kw)

            revision = doc.revision
            with patch.object(viewer, "_preview_volume", side_effect=preview):
                button.click()
            ref = viewer._renal_reference
            assert ref is not None and ref.matches(record.source)
            assert dialogs == [button.text()] and doc.revision == revision + 1
            output_mask = layer.mask
            assert score(output_mask, truth, z) == scores["assisted"]
            np.testing.assert_array_equal(output_mask[z], baseline[z])
            mask_sha = hashlib.sha256(output_mask.tobytes()).hexdigest()
            viewer.btn_undo.click()
            np.testing.assert_array_equal(layer.mask, baseline)
            cached, _ = viewer._renal_reference_for_source(record.source, lambda: True)
            assert cached is ref
            result = {
                "case": args.case_dir.name,
                "side": args.side,
                "start_fraction": 0.25,
                "seed_slice": z + 1,
                "normal_button": button.text(),
                "real_cpu_worker": True,
                "cached_reference_reused": True,
                "source_voxels_and_affine_match": True,
                "local_overlay_toggled": True,
                "accepted_mask_sha256": mask_sha,
                "undo_restores_seed": True,
                "scores": scores,
            }
            args.output.parent.mkdir(exist_ok=True, parents=True)
            with args.output.open("x") as stream:
                json.dump(result, stream, indent=2, ensure_ascii=False)
            print(json.dumps(result["scores"]))
        finally:
            viewer.close()
            app.processEvents()


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("case_dir", "preflight", "output"):
        cli.add_argument(name, type=Path)
    cli.add_argument("--side", choices=("left", "right"), default="left")
    run(cli.parse_args())
