"""Offline admission, transfer, and geometry regression checks."""
import copy
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import patch

import numpy as np
import SimpleITK as sitk

import p5_remind_batch as batch
from p5_remind_geometry import (
    _read_zip_dicoms,
    _verified_zip_snapshot,
    export_batch,
    mr_volume,
    pullback_nearest_seg,
    seg_mask,
    seg_native_volume,
)


def fixture():
    clinical = {p: {"histopathology": "Glioblastoma", "who_grade": "4"} for p in batch.PATIENTS}
    rows = {}
    for modality, desc in (("MR", batch.MR_DESC), ("SEG", batch.SEG_DESC)):
        rows[modality] = [{"PatientID": p, "StudyDesc": "Preop", "Modality": modality,
                           "SeriesDescription": desc, "SeriesInstanceUID": f"1.2.{n}.{1 if modality == 'MR' else 2}",
                           "StudyInstanceUID": f"1.2.{n}", "FileSize": 100, "ImageCount": 1}
                          for n, p in zip(batch.CASES, batch.PATIENTS, strict=True)]
    return clinical, rows


def manifest():
    clinical, rows = fixture()
    return batch.select_manifest(clinical, rows["MR"], rows["SEG"], {"clinical": "a", "MR": "b", "SEG": "c"})


class Response(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *args): self.close()


class TestAdmission(unittest.TestCase):
    def test_pathology_ambiguity_and_study(self):
        clinical, rows = fixture()
        clinical["ReMIND-017"] = {"histopathology": "Atypical meningioma", "who_grade": "2"}
        self.assertEqual(len(batch.select_manifest(clinical, rows["MR"], rows["SEG"], {"clinical": "a", "MR": "b", "SEG": "c"})["cases"]), 15)
        for bad in ("Atypical meningioma", "not glioblastoma", "Glioblastoma metastasis"):
            clinical["ReMIND-002"]["histopathology"] = bad
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "not an eligible glioma"):
                batch.select_manifest(clinical, rows["MR"], rows["SEG"], {"clinical": "a", "MR": "b", "SEG": "c"})
        clinical, rows = fixture()
        rows["MR"].append(dict(rows["MR"][0]))
        with self.assertRaisesRegex(ValueError, "selection yielded 2"):
            batch.select_manifest(clinical, rows["MR"], rows["SEG"], {"clinical": "a", "MR": "b", "SEG": "c"})
        rows["MR"].pop()
        rows["SEG"][0]["StudyInstanceUID"] = "9.9.9"
        with self.assertRaisesRegex(ValueError, "StudyInstanceUID mismatch"):
            batch.select_manifest(clinical, rows["MR"], rows["SEG"], {"clinical": "a", "MR": "b", "SEG": "c"})

    def test_zip_traversal_and_bomb(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.zip"
            for name, size, error in (("../escape.dcm", 1, "unsafe"), ("a.dcm", 2 * 1024 * 1024, "expanded")):
                with zipfile.ZipFile(path, "w") as z: z.writestr(name, b"x" * size)
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, error):
                    batch.validate_zip(path, 1, 1)

    def test_budget_and_no_retry(self):
        m = manifest()
        m["cases"] = m["cases"][:1]
        with tempfile.TemporaryDirectory() as tmp, patch.object(batch, "CEILING", 10), patch.object(batch, "CHUNK", 4), patch.object(batch, "prepare_metadata", return_value=m), patch.object(batch, "validate_cached_manifest"), patch.object(batch.urllib.request, "urlopen", side_effect=lambda *a, **k: Response(b"a" * 11)):
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError, "ceiling"): batch.download_series(m, root)
            ledger = json.loads((root / "transfer_ledger.json").read_text())
            self.assertEqual(ledger["reserved_bytes"], 10)
            self.assertEqual(next(iter(ledger["series"].values()))["status"], "failed")
            with self.assertRaisesRegex(RuntimeError, "manual review"): batch.download_series(m, root)

    def test_manifest_tamper_before_network(self):
        expected = manifest()
        with tempfile.TemporaryDirectory() as tmp, patch.object(batch, "prepare_metadata", return_value=expected), patch.object(batch, "validate_cached_manifest", side_effect=lambda m, root: (_ for _ in ()).throw(ValueError("manifest differs from pinned clinical/catalog selection")) if m != expected else None), patch.object(batch.urllib.request, "urlopen", side_effect=AssertionError("network must not run")):
            for change in (lambda m: m["cases"][0]["series"][0].update(series_instance_uid="9.9.9"),
                           lambda m: m["cases"].append({"patient_id": "ReMIND-017"})):
                tampered = copy.deepcopy(expected)
                change(tampered)
                with self.assertRaisesRegex(ValueError, "manifest differs"):
                    batch.download_series(tampered, Path(tmp))

    def test_export_pathology_tamper_before_decode(self):
        clinical, rows = fixture()
        expected = manifest()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta = root / "metadata"
            meta.mkdir()
            raw_clinical = b"clinical-fixture"
            (meta / "clinical.xlsx").write_bytes(raw_clinical)
            raw = {k: json.dumps(rows[k]).encode() for k in ("MR", "SEG")}
            for k in raw: (meta / f"getSeries-{k}.json").write_bytes(raw[k])
            expected["clinical_sha256"] = batch.sha256(raw_clinical)
            expected["query_sha256"] = {k: batch.sha256(raw[k]) for k in raw}
            tampered = copy.deepcopy(expected)
            tampered["cases"][0]["histopathology"] = "Atypical meningioma"
            with patch.object(batch, "CLINICAL_SHA256", batch.sha256(raw_clinical)), patch.object(batch, "QUERY_SHA256", {k: batch.sha256(raw[k]) for k in raw}), patch.object(batch, "clinical_rows", return_value=clinical), patch("p5_remind_geometry.export_case", side_effect=AssertionError("decode must not run")):
                with self.assertRaisesRegex(ValueError, "manifest differs"):
                    export_batch(tampered, root)

    def test_zip_snapshot_stays_identical_through_decode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "archive.zip"
            def make(marker):
                memory = io.BytesIO()
                with zipfile.ZipFile(memory, "w") as z: z.writestr("one.dcm", marker)
                return memory.getvalue()
            original, replacement = make(b"A"), make(b"B")
            path.write_bytes(original)
            blob, digest = _verified_zip_snapshot(path, {"status": "complete", "sha256": batch.sha256(original)})
            self.assertEqual(digest, batch.sha256(original))
            path.write_bytes(replacement)
            with patch("p5_remind_geometry.pydicom.dcmread", side_effect=lambda stream: stream.read()):
                self.assertEqual(_read_zip_dicoms(blob, 1, 100), [b"A"])
            with self.assertRaisesRegex(ValueError, "snapshot differs"):
                _verified_zip_snapshot(path, {"status": "complete", "sha256": batch.sha256(original)})


def slices():
    base = dict(PatientID="ReMIND-002", StudyInstanceUID="1.2.3", SeriesInstanceUID="1.2.4",
                FrameOfReferenceUID="1.2.5", Rows=4, Columns=4,
                ImageOrientationPatient=[1, 0, 0, 0, 1, 0], PixelSpacing=[1, 1])
    return [Obj(**base, SOPInstanceUID=f"1.2.6.{i}", ImagePositionPatient=[0, 0, float(i)],
                pixel_array=np.ones((4, 4), dtype=np.uint16)) for i in range(3)]


def seg(pos=(1, 1, 1), pixels=None):
    def seq(**kwargs): return [Obj(**kwargs)]
    frame = Obj(PlanePositionSequence=seq(ImagePositionPatient=pos),
                SegmentIdentificationSequence=seq(ReferencedSegmentNumber=1))
    shared = Obj(PlaneOrientationSequence=seq(ImageOrientationPatient=[1, 0, 0, 0, 1, 0]),
                 PixelMeasuresSequence=seq(PixelSpacing=[1, 1]))
    return Obj(PatientID="ReMIND-002", StudyInstanceUID="1.2.3", SeriesInstanceUID="1.2.7", FrameOfReferenceUID="1.2.5",
               Modality="SEG", SegmentationType="BINARY", SegmentSequence=seq(SegmentNumber=1, SegmentLabel="Tumor"),
               NumberOfFrames=1, Rows=2, Columns=2, PerFrameFunctionalGroupsSequence=[frame], SharedFunctionalGroupsSequence=[shared],
               pixel_array=np.ones((1, 2, 2), dtype=np.uint8) if pixels is None else pixels)


class TestGeometry(unittest.TestCase):
    def test_grid_empty_outside_study_and_reference_rejection(self):
        image, lps, _ras, frame, sops, _ = mr_volume(slices(), "ReMIND-002", "1.2.4", "1.2.3")
        def run(s):
            with patch("p5_remind_geometry._explicit_refs", return_value=(set(), set())):
                return seg_mask(s, image.shape, lps, "ReMIND-002", "1.2.3", frame, "1.2.4", sops)
        self.assertEqual(int(run(seg())[0].sum()), 4)
        bad = [(seg(pos=(1.01, 1, 1)), "off MR grid"),
               (seg(pos=(3, 3, 1)), "outside MR grid"),
               (seg(pixels=np.zeros((1, 2, 2), dtype=np.uint8)), "empty SEG mask")]
        wrong_study = seg()
        wrong_study.StudyInstanceUID = "9.9.9"
        bad.append((wrong_study, "Study/FoR mismatch"))
        for s, error in bad:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error): run(s)
        with patch("p5_remind_geometry._explicit_refs", return_value=({"9.9.9"}, set())):
            with self.assertRaisesRegex(ValueError, "explicitly references"):
                seg_mask(seg(), image.shape, lps, "ReMIND-002", "1.2.3", frame, "1.2.4", sops)

    def test_seg_uid_duplicate_frame_and_corner_combination(self):
        image, lps, _ras, frame, sops, _ = mr_volume(slices(), "ReMIND-002", "1.2.4", "1.2.3")
        def run(s):
            with patch("p5_remind_geometry._explicit_refs", return_value=(set(), set())):
                return seg_mask(s, image.shape, lps, "ReMIND-002", "1.2.3", frame, "1.2.4", sops, "1.2.7")
        wrong_uid = seg()
        wrong_uid.SeriesInstanceUID = "9.9.9"
        with self.assertRaisesRegex(ValueError, "SeriesInstanceUID"):
            run(wrong_uid)
        duplicate = seg()
        duplicate.NumberOfFrames = 2
        duplicate.PerFrameFunctionalGroupsSequence *= 2
        duplicate.pixel_array = np.ones((2, 2, 2), dtype=np.uint8)
        with self.assertRaisesRegex(ValueError, "overlapping SEG frame"):
            run(duplicate)
        corner = seg()
        corner.SharedFunctionalGroupsSequence[0].PlaneOrientationSequence[0].ImageOrientationPatient = [1, 0.0008, 0, 0.0008, 1, 0]
        with self.assertRaisesRegex(ValueError, "corner off MR grid"):
            run(corner)

    def test_native_seg_regular_fit_and_identity_gates(self):
        s = seg()
        s.NumberOfFrames = 3
        s.PerFrameFunctionalGroupsSequence = [copy.deepcopy(s.PerFrameFunctionalGroupsSequence[0]) for _ in range(3)]
        for i, frame in enumerate(s.PerFrameFunctionalGroupsSequence):
            frame.PlanePositionSequence[0].ImagePositionPatient = [1, 1, float(i)]
        s.pixel_array = np.ones((3, 2, 2), dtype=np.uint8)
        def run(obj):
            with patch("p5_remind_geometry._explicit_refs", return_value=(set(), set())):
                return seg_native_volume(obj, "ReMIND-002", "1.2.3", "1.2.5", "1.2.4", {"1.2.6.0"}, "1.2.7")
        source, affine, evidence = run(s)
        self.assertEqual(source.shape, (3, 2, 2))
        self.assertLess(evidence["seg_grid_fit_residual_mm"], 0.001)
        self.assertAlmostEqual(affine[2, 2], 1)
        irregular = copy.deepcopy(s)
        irregular.PerFrameFunctionalGroupsSequence[1].PlanePositionSequence[0].ImagePositionPatient = [1, 1, 1.2]
        with self.assertRaisesRegex(ValueError, "irregular SEG frame grid"):
            run(irregular)
        wrong = copy.deepcopy(s)
        wrong.FrameOfReferenceUID = "9.9"
        with self.assertRaisesRegex(ValueError, "Study/FoR mismatch"):
            run(wrong)

    def test_physical_pullback_non_diagonal_and_boundary_oracle(self):
        source = np.zeros((3, 4, 5), dtype=np.uint8)
        source[0, 0, 0] = 1
        source[1, 1, 2] = 1
        source[2, 3, 4] = 1
        seg_affine = np.array([[0, -1, 0, 4], [2, 0, 0, 0], [0, 0, 3, 0], [0, 0, 0, 1]], float)
        mr_affine = np.eye(4)
        shape = (7, 9, 7)
        actual, evidence = pullback_nearest_seg(source, seg_affine, shape, mr_affine)
        oracle = np.zeros(shape, dtype=np.uint8)
        inverse = np.linalg.inv(seg_affine)
        for z in range(shape[0]):
            for y in range(shape[1]):
                for x in range(shape[2]):
                    world = mr_affine @ np.array([x, y, z, 1.0])
                    idx = (inverse @ world)[:3]
                    rounded = np.floor(idx + 0.5).astype(int)
                    if np.all(rounded >= 0) and np.all(rounded < np.array(source.shape[::-1])):
                        oracle[z, y, x] = source[rounded[2], rounded[1], rounded[0]]
        np.testing.assert_array_equal(actual, oracle)
        def itk_image(array, affine):
            image = sitk.GetImageFromArray(array)
            axes = affine[:3, :3]
            spacing = np.linalg.norm(axes, axis=0)
            image.SetSpacing(tuple(spacing))
            image.SetDirection(tuple((axes / spacing).ravel()))
            image.SetOrigin(tuple(affine[:3, 3]))
            return image
        itk = sitk.GetArrayFromImage(sitk.Resample(
            itk_image(source, seg_affine), itk_image(np.zeros(shape, np.uint8), mr_affine),
            sitk.Transform(), sitk.sitkNearestNeighbor, 0, sitk.sitkUInt8))
        np.testing.assert_array_equal(actual, itk)
        self.assertEqual(evidence["original_foreground_voxels"], 3)
        edge = np.zeros((2, 2, 2), np.uint8)
        edge[0, 0, 0] = 1
        shifted = np.eye(4)
        shifted[0, 3] = -0.4
        edge_actual, _ = pullback_nearest_seg(edge, np.eye(4), (2, 2, 2), shifted)
        self.assertEqual(edge_actual[0, 0, 0], 1)
        outside = np.eye(4)
        outside[0, 3] = -2
        with self.assertRaisesRegex(ValueError, "outside MR voxel support"):
            pullback_nearest_seg(edge, np.eye(4), (2, 2, 2), outside)
        upper_edge = np.eye(4)
        upper_edge[0, 3] = -1.5
        with self.assertRaisesRegex(ValueError, "outside MR voxel support"):
            pullback_nearest_seg(edge, np.eye(4), (2, 2, 2), upper_edge)


if __name__ == "__main__": unittest.main()
