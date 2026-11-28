"""Run the synthetic default/optional branch paths through the actual Qt dialog."""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
from validate_renal_margin import AFFINE, FIRST, ROOT, SECOND, digest, synthetic_input


def run():
    with tempfile.TemporaryDirectory(prefix="mui-synthetic-renal-qt-") as temporary:
        directory = Path(temporary)
        # Isolate settings before importing the GUI, test helper or creating QApplication.
        os.environ["MUI_PROJECT_SETTINGS_INI"] = str(directory / "settings.ini")
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        sys.path.insert(0, str(ROOT / "tests"))
        from pydicom.uid import generate_uid
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import (
            QApplication,
            QCheckBox,
            QDialogButtonBox,
            QLabel,
            QPushButton,
            QSlider,
        )
        from test_gui import _write_min_dcm

        from main import MedicalViewer
        from workstation_ui import renal_tracking as tracking
        from workstation_ui.object_tools import _BoundRenalReference

        app = QApplication.instance() or QApplication([])
        events = []
        for weak in (False, True):
            hu, manual, local, z, labels, truth = synthetic_input(False, ongoing_response=weak)
            hu = np.rint(hu).astype(np.int16)
            case = directory / ("optional" if weak else "default")
            data = case / "ct"
            data.mkdir(parents=True)
            sid, study, frame = (generate_uid() for _ in range(3))
            for k, plane in enumerate(hu):
                _write_min_dcm(
                    str(data / f"{k:03}.dcm"),
                    plane.shape,
                    sid,
                    k * 4.0,
                    k + 1,
                    pixels=plane,
                    study_uid=study,
                    rescale_type="HU",
                    intercept=0,
                    pixel_spacing=(0.7, 0.7),
                    for_uid=frame,
                )
            viewer = MedicalViewer(project_dir=str(case / "projects"), autosave=False)
            viewer._kickoff_ai = lambda: None
            try:
                viewer.load_data(str(data))
                viewer.show()
                app.processEvents()
                viewer.btn_new_lesion.click()
                viewer.slider_slice.setValue(z)
                doc, record, layer = viewer._object_context()
                doc.edit_mask(
                    viewer.active_series_uid, manual != 0, manual, layer_id=layer.layer_id
                )
                viewer._sync_committed_edit()
                np.testing.assert_array_equal(record.source.volume, hu)
                np.testing.assert_allclose(record.source.affine[:3, :3], AFFINE[:3, :3])
                reference = _BoundRenalReference.from_worker(record.source, labels)
                offered = []
                expected, meta = tracking.fuse_renal_arrays(
                    manual,
                    local,
                    z,
                    labels,
                    record.source.affine,
                    volume=record.source.volume,
                    optional_cap_planes=offered,
                )
                assert tuple(meta["ct_branch_optional_z0" if weak else "ct_branch_default_z0"]) == (
                    FIRST,
                    SECOND,
                )
                candidates = dict(offered)
                for action in (
                    ("default", "select_first", "select_second")
                    if weak
                    else ("cancel", "default", "exclude_second")
                ):
                    viewer.slider_slice.setValue(z)
                    preview = viewer._preview_volume
                    seen = []
                    errors = []

                    def inspect(
                        *args,
                        action=action,
                        weak=weak,
                        seen=seen,
                        errors=errors,
                        preview=preview,
                        **kwargs,
                    ):
                        def click():
                            dialog = QApplication.activeModalWidget()
                            try:
                                jump = dialog.findChild(
                                    QPushButton,
                                    "renalOptionalJump" if weak else "renalUpperDisagreementJump",
                                )
                                slider = dialog.findChild(QSlider)
                                keep = dialog.findChild(QCheckBox, "propagationKeepSlice")
                                buttons = dialog.findChild(QDialogButtonBox)
                                assert jump and keep and slider and buttons
                                jump.click()
                                assert slider.value() == FIRST
                                for k in (FIRST, SECOND):
                                    slider.setValue(k)
                                    assert keep.isChecked() == (not weak)
                                    seen.append({"z0": k, "checked_at_open": keep.isChecked()})
                                if action in ("select_first", "select_second", "exclude_second"):
                                    slider.setValue(FIRST if action == "select_first" else SECOND)
                                    keep.click()
                                if not weak:
                                    notes = [n.text() for n in dialog.findChildren(QLabel)]
                                    assert any("18–19" in n for n in notes)
                                buttons.button(
                                    QDialogButtonBox.Cancel
                                    if action == "cancel"
                                    else QDialogButtonBox.Ok
                                ).click()
                            except Exception as exc:
                                errors.append(exc)
                                dialog.reject()

                        QTimer.singleShot(0, click)
                        return preview(*args, **kwargs)

                    revision = doc.revision
                    # Supply a known overgrown local segmentation and same-source
                    # anatomical map. Fusion, UI selection, history and undo are real.
                    with (
                        patch.object(tracking, "track_renal_seed", return_value=local),
                        patch.object(
                            viewer, "_renal_reference_for_source", return_value=(reference, "")
                        ),
                        patch.object(viewer, "_preview_volume", side_effect=inspect),
                    ):
                        viewer.btn_track_renal_with_model.click()
                    if errors:
                        raise errors[0]
                    assert len(seen) == 2
                    if action == "cancel":
                        assert doc.revision == revision
                        np.testing.assert_array_equal(layer.mask, manual)
                    else:
                        wanted = expected.copy()
                        if action == "select_first":
                            wanted[FIRST] = candidates[FIRST]
                        if action == "select_second":
                            wanted[SECOND] = candidates[SECOND]
                        if action == "exclude_second":
                            wanted[SECOND] = 0
                        np.testing.assert_array_equal(layer.mask, wanted)
                        viewer.btn_undo.click()
                        np.testing.assert_array_equal(layer.mask, manual)
                    events.append(
                        {
                            "signal": "continuing" if weak else "ended",
                            "action": action,
                            "review": seen,
                        }
                    )
            finally:
                viewer.close()
                app.processEvents()
        return {
            "data": "synthetic native CT reloaded through DICOM; preset local trajectory and verified in-memory same-source organ map",
            "script_sha256": digest(__file__),
            "production_view_sha256": digest(ROOT / "workstation_ui/object_tools.py"),
            "checks": events,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    text = json.dumps(run(), indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
