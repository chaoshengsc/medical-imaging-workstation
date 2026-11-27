"""Round-trip contracts for the object folder, including the pre-versioned writer layout."""

import gzip
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PySide6.QtGui import QImage

from workstation_ui.object_bundle import read_object_bundle
from workstation_ui.object_masks import export_object


class ObjectBundleIO(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.mask = np.zeros((5, 13, 17), dtype=np.uint8)
        self.mask[1, 4:7, 5:8] = 1
        self.mask[3, 6:9, 4:6] = 255
        self.source = SimpleNamespace(
            volume=np.zeros(self.mask.shape, dtype=np.float32),
            geometry=SimpleNamespace(hu_calibrated=False),
            intensity_unit="stored",
            source_binding={"digest": "synthetic-source"},
            geometry_binding={"digest": "synthetic-geometry"},
            study_uid="1.2.3", series_uid="1.2.3.4",
            datasets=[SimpleNamespace(SOPInstanceUID=str(i), PatientID="synthetic",
                                      IssuerOfPatientID="fixture") for i in range(len(self.mask))],
            affine=np.array([[0, -1.25, 0, 17], [0.75, 0, 0, -14],
                             [0, 0, 3.5, 42], [0, 0, 0, 1.]]),
        )
        self.path = export_object(self.root, self.source, self.mask, "左眼", details={
            "layer_id": "working-manual", "lesion_id": "example", "color": "#cc8833",
        })
        self.manifest = self.path / "manifest.json"
        self.meta = json.loads(self.manifest.read_text(encoding="utf-8"))

    def test_new_bundle_binds_patient_and_label_values(self):
        loaded, meta = read_object_bundle(self.path, self.source)
        np.testing.assert_array_equal(loaded, self.mask)
        self.assertEqual(meta["name"], "左眼")
        for ds in self.source.datasets:
            ds.IssuerOfPatientID = "other-issuer"
        with self.assertRaisesRegex(ValueError, "patient"):
            read_object_bundle(self.path, self.source)
        for ds in self.source.datasets:
            ds.IssuerOfPatientID = "fixture"
        nrrd = self.path / "mask.nrrd"
        head = nrrd.read_bytes().split(b"\n\n", 1)[0]
        changed = self.mask.copy()
        changed[changed == 1] = 255
        nrrd.write_bytes(head + b"\n\n" + gzip.compress(changed.tobytes()))
        with self.assertRaisesRegex(ValueError, "checksum"):
            read_object_bundle(self.path, self.source)

    def test_legacy_inline_layout_and_slice_witnesses(self):
        for key in ("bundle_schema", "patient_binding_sha256", "mask_sha256"):
            del self.meta[key]
        self.manifest.write_text(json.dumps(self.meta), encoding="utf-8")
        # Pin the on-disk version that existed before MUI could reopen folders.
        old_header = (
            b"NRRD0005\ntype: uint8\ndimension: 3\nspace: left-posterior-superior\n"
            b'sizes: 17 13 5\nspace directions: (0,0.75,0) (-1.25,0,0) (0,0,3.5)\n'
            b'space units: "mm" "mm" "mm"\nencoding: gzip\nspace origin: (17,-14,42)\n\n'
        )
        nrrd = self.path / "mask.nrrd"
        nrrd.write_bytes(old_header + gzip.compress(self.mask.tobytes()))
        loaded, _ = read_object_bundle(self.path, self.source)
        np.testing.assert_array_equal(loaded, self.mask)
        target = self.path / "slices/00002.png"
        image = QImage(str(target))
        image.fill(0)
        self.assertTrue(image.save(str(target)))
        with self.assertRaisesRegex(ValueError, "slice PNG differ"):
            read_object_bundle(self.path, self.source)

    def test_wrong_grid_sop_order_or_incomplete_data_rejected(self):
        changed = dict(self.meta)
        changed["slice_sop_instance_uids"] = list(reversed(changed["slice_sop_instance_uids"]))
        self.manifest.write_text(json.dumps(changed), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "binding"):
            read_object_bundle(self.path, self.source)
        self.manifest.write_text(json.dumps(self.meta), encoding="utf-8")
        nrrd = self.path / "mask.nrrd"
        original = nrrd.read_bytes()
        nrrd.write_bytes(original.replace(b"(17,-14,42)", b"(16,-14,42)"))
        with self.assertRaisesRegex(ValueError, "header"):
            read_object_bundle(self.path, self.source)
        nrrd.write_bytes(original[:-8])
        with self.assertRaises(ValueError):
            read_object_bundle(self.path, self.source)
