"""Exercise the workstation's real Qt kidney button on a complete KiTS23 study.

Use PYTHONPATH=tests:. with the existing dicom_gui interpreter. The NIfTI samples
and patient coordinates are preserved in temporary, explicitly derived CT DICOMs
with research-only identifiers. No original DICOM demographics are inferred.
"""

import argparse
import hashlib
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

import nibabel as nib
import numpy as np
from kits23_single_slice import native_lps, split_reference
from pydicom.uid import generate_uid
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QDialogButtonBox
from scipy import ndimage
from test_gui import _write_min_dcm

from main import MedicalViewer
from workstation_ui.renal_tracking import propagate_renal_ct


def run(case_dir, output):
    image, labels = (nib.load(case_dir / name) for name in ("imaging.nii.gz", "segmentation.nii.gz"))
    assert image.shape == labels.shape
    np.testing.assert_allclose(image.affine, labels.affine, rtol=0, atol=1e-5)
    ct, affine = native_lps(image)
    reference, reference_affine = native_lps(labels)
    np.testing.assert_allclose(affine, reference_affine, rtol=0, atol=1e-5)
    right = reference.copy() != 0
    right[:, :, split_reference(reference):] = False
    z_list = np.flatnonzero(right.any(axis=(1, 2)))
    z = int(z_list[round((len(z_list) - 1) * 0.5)])
    components, _ = ndimage.label(right[z])
    seed = components == 1 + np.argmax(np.bincount(components.ravel())[1:])
    del reference
    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory(prefix="mui-public-renal-qt-") as name:
        work = Path(name)
        dcm = work / "ct"
        dcm.mkdir()
        study_uid, series_uid, frame = generate_uid(), generate_uid(), generate_uid()
        sx, sy, sz = np.diag(affine)[:3]
        assert sz == 1.0  # The preselected 00002 acquisition matches the writer's thickness.
        for i, plane in enumerate(ct):
            stored = plane.astype(np.int16)
            assert np.array_equal(plane, stored)
            origin = (affine @ [0, 0, i, 1])[:3]
            _write_min_dcm(
                str(dcm / f"{i:04d}.dcm"), plane.shape, series_uid, origin[2], i + 1,
                pid="PUBLIC_KITS_RESEARCH", ipp=origin, pixel_spacing=(sy, sx), pixels=stored,
                image_type=("DERIVED", "PRIMARY", "AXIAL"), rescale_type="HU", intercept=0,
                study_uid=study_uid, for_uid=frame,
            )
        viewer = MedicalViewer(project_dir=str(work / "project"), autosave=False)
        viewer._kickoff_ai = lambda: None
        try:
            viewer.load_data(str(dcm))
            viewer.show()
            app.processEvents()
            viewer.btn_new_lesion.click()
            viewer.slider_slice.setValue(z)
            doc, rec, layer = viewer._object_context()
            src = rec.source
            assert viewer.btn_track_renal.isEnabled() and src.volume.shape == ct.shape
            np.testing.assert_allclose(src.affine, affine, rtol=0, atol=1e-5)
            for i, plane in enumerate(ct):
                np.testing.assert_array_equal(src.volume[i], plane)
            del ct
            ids = np.flatnonzero(seed) + z * seed.size
            doc.edit_mask(src.series_uid, ids, 255)
            viewer._sync_committed_edit()
            expected = propagate_renal_ct(src, layer.mask, z)
            revision = doc.revision
            real_preview = viewer._preview_volume
            dialogs = []

            def accept_real_dialog(*args, **kwargs):
                def interact():
                    dialog = QApplication.activeModalWidget()
                    buttons = dialog.findChild(QDialogButtonBox)
                    dialogs.append(dialog.windowTitle())
                    buttons.button(QDialogButtonBox.Ok).click()
                QTimer.singleShot(0, interact)
                return real_preview(*args, **kwargs)

            with patch.object(viewer, "_preview_volume", side_effect=accept_real_dialog):
                viewer.btn_track_renal.click()
            assert dialogs == [viewer.btn_track_renal.text()] and doc.revision == revision + 1
            np.testing.assert_array_equal(layer.mask, expected)
            assert np.array_equal(layer.mask[z] != 0, seed)
            fingerprint = hashlib.sha256(layer.mask.tobytes()).hexdigest()
            hits = int(np.count_nonzero(np.any((layer.mask != 0) & right, axis=(1, 2)))) - 1
            assert hits > 1
            viewer.btn_undo.click()
            assert np.count_nonzero(layer.mask) == seed.sum()
            assert np.array_equal(layer.mask[z] != 0, seed)
            result = dict(
                public_case=case_dir.name, side="right", seed_1based=z + 1,
                image_shape_zyx=src.volume.shape, reference_other_slices=len(z_list) - 1,
                hit_other_slices=hits, stored_hu_exact=True, corners_and_grid_equal=True,
                preview_accepted=True, gui_equals_kernel=True, result_sha256=fingerprint,
                undo_restored_seed=True,
            )
            with output.open("x", encoding="utf-8") as out:
                json.dump(result, out, indent=2)
        finally:
            viewer.close()
            app.processEvents()


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("case_dir", type=Path)
    cli.add_argument("output", type=Path)
    options = cli.parse_args()
    run(options.case_dir, options.output)
