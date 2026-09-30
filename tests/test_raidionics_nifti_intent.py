"""Synthetic source/evaluation contracts; no patient files or model execution."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import nibabel as nib
import numpy as np

from experiments import raidionics_nifti_intent as contract


class NiftiIntentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/private/tmp")
        self.root = Path(self.temp.name)
        self.affine = np.array([[0, -1.25, 0, 17.5], [1.5, 0, 0, -31.25],
                                [0, 0, 2, 8.75], [0, 0, 0, 1]], dtype=float)
        self.image_path = self.write("synthetic_t1c.nii.gz",
            np.arange(12 * 14 * 10, dtype=np.int16).reshape(12, 14, 10), self.affine)
        self.mask_path = self.write("synthetic_gtv.nii.gz", self.mask_array())
        self._original_pins = {name: getattr(contract, name) for name in
            ("ARCHIVE_MD5", "ARCHIVE_BYTES", "ACQUISITION_RECEIPT_SHA256", "HEADER_MANIFEST_SHA256")}
        self.bundle_counter = 0
        self.bundle = self.archive_bundle(self.image_path, self.mask_path)
        self.role_path = self.role_record(self.image_path, self.bundle)
        self.intent = self.capture_with_bundle(self.image_path, self.bundle, self.role_path)
        self.pair_path = self.pair_record(self.image_path, self.mask_path, self.bundle)

    def tearDown(self):
        for name, value in self._original_pins.items():
            setattr(contract, name, value)
        self.temp.cleanup()

    def write(self, name, array, affine=None, *, units="mm", qform=None, sform=None, subdir=None):
        directory = self.root / subdir if subdir else self.root
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        image = nib.Nifti1Image(array, affine if affine is not None else self.affine)
        image.header.set_xyzt_units(units, "sec")
        image.header.set_slope_inter(1, 0)
        image.set_qform(qform if qform is not None else image.affine, code=1)
        image.set_sform(sform if sform is not None else image.affine, code=1)
        nib.save(image, path)
        return path

    def write_scaled(self, name, array, slope, intercept):
        image = nib.Nifti1Image(array, self.affine)
        image.header.set_xyzt_units("mm", "sec")
        image.header.set_slope_inter(slope, intercept)
        image.set_qform(self.affine, code=1)
        image.set_sform(self.affine, code=1)
        path = self.root / name
        nib.save(image, path)
        return path

    @staticmethod
    def mask_array():
        mask = np.zeros((12, 14, 10), np.uint8)
        mask[3:6, 4:8, 2:5] = 1
        return mask

    @staticmethod
    def write_json(path, payload):
        path.write_bytes(contract._json_bytes(payload))
        return path

    @staticmethod
    def case_key(path):
        return path.name.removesuffix("_t1c.nii.gz").removesuffix("_t1c.nii").removesuffix("_gtv.nii.gz").removesuffix("_gtv.nii")

    def archive_bundle(self, *files, duplicate=None):
        self.bundle_counter += 1
        directory = self.root / f"bundle-{self.bundle_counter}"
        directory.mkdir()
        archive = directory / contract.DATASET_NAME
        images = [path for path in files if path.name.lower().endswith(("_t1c.nii.gz", "_t1c.nii"))]
        masks = [path for path in files if path.name.lower().endswith(("_gtv.nii.gz", "_gtv.nii"))]
        if len(images) != 1 or len(masks) > 1:
            raise AssertionError("synthetic archive requires one image and at most one reference")
        image_path = images[0]
        image_key = self.case_key(image_path)
        if masks:
            mask_path = masks[0]
        else:
            mask_path = directory / f"{image_key}_gtv.nii.gz"
            mask_path.write_bytes(self.mask_path.read_bytes())
        pair_paths = [(image_path, mask_path)]
        for sample in (2, 3):
            filler_image = directory / f"synthetic-{sample}_t1c.nii.gz"
            filler_mask = directory / f"synthetic-{sample}_gtv.nii.gz"
            filler_image.write_bytes(image_path.read_bytes())
            filler_mask.write_bytes(mask_path.read_bytes())
            pair_paths.append((filler_image, filler_mask))
        members, manifest_pairs, total_bytes = {}, [], 0
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zipped:
            for sample_index, (sample_image, sample_mask) in enumerate(pair_paths, 1):
                key = self.case_key(sample_image)
                parent = f"BraTS-MEN-RT/{key}"
                file_entries = {}
                for role, path in (("t1c", sample_image), ("gtv", sample_mask)):
                    member = f"{parent}/{path.name}"
                    zipped.write(path, member)
                    digest, count = contract._sha256_file(path)
                    file_entries[role] = {"archive_entry": member, "bytes": count, "header": {},
                        "local_relative_path": f"{key}/{path.name}", "sha256": digest, "zip_crc32": 0}
                    total_bytes += count
                    if sample_index == 1:
                        members[path.name] = member
                manifest_pairs.append({"sample_index": sample_index, "archive_parent": parent,
                    "files": file_entries,
                    "geometry": {"same_shape": True, "max_affine_element_diff": 0.0,
                                 "max_corner_distance_mm": 0.0, "passed": True}})
            if duplicate is not None:
                path, member = duplicate
                zipped.write(path, member)
        with zipfile.ZipFile(archive, "r") as zipped:
            for pair in manifest_pairs:
                for entry in pair["files"].values():
                    entry["zip_crc32"] = zipped.getinfo(entry["archive_entry"]).CRC
        archive_bytes = archive.stat().st_size
        archive_md5 = hashlib.md5(archive.read_bytes()).hexdigest()
        receipt = {"status": "downloaded_verified",
                   "expected": {"bytes": archive_bytes, "id": contract.SYNAPSE_ENTITY,
                       "md5": archive_md5, "name": contract.DATASET_NAME, "version": contract.SYNAPSE_VERSION},
                   "actual_bytes": archive_bytes, "actual_md5": archive_md5,
                   "pixel_decoding": False, "extracted": False}
        receipt_path = directory / "acquisition.json"
        receipt_path.write_bytes(contract._json_bytes(receipt))
        manifest = {"seed": contract.HEADER_SAMPLE_SEED, "sample_count": 3,
            "budget_bytes": contract.MAX_FILE_BYTES, "affine_atol": 1e-5, "corner_atol_mm": 0.001,
            "archive_id": contract.SYNAPSE_ENTITY, "archive_version": contract.SYNAPSE_VERSION,
            "archive_md5": archive_md5, "voxel_payload_read": False, "inference_run": False,
            "patient_independence_verified": False, "status": "header_geometry_passed",
            "pairs": manifest_pairs, "selected_extracted_bytes": total_bytes}
        manifest_path = directory / "report.json"
        manifest_path.write_bytes(contract._json_bytes(manifest))
        contract.ARCHIVE_MD5 = archive_md5
        contract.ARCHIVE_BYTES = archive_bytes
        contract.ACQUISITION_RECEIPT_SHA256 = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
        contract.HEADER_MANIFEST_SHA256 = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        return {"archive_path": archive, "receipt_path": receipt_path, "manifest_path": manifest_path,
                "manifest_sha256": contract.HEADER_MANIFEST_SHA256, "members": members}

    def role_record(self, path, bundle):
        digest, count = contract._sha256_file(path)
        case_key = self.case_key(path)
        record = {"version": contract.ROLE_RECORD_VERSION, "dataset": contract.DATASET_NAME,
                  "synapse_entity": contract.SYNAPSE_ENTITY, "synapse_version": contract.SYNAPSE_VERSION,
                  "archive_md5": contract.ARCHIVE_MD5, "archive_bytes": contract.ARCHIVE_BYTES,
                  "archive_path": str(bundle["archive_path"]), "receipt_path": str(bundle["receipt_path"]),
                  "receipt_sha256": contract.ACQUISITION_RECEIPT_SHA256,
                  "member_path": bundle["members"][path.name], "case_key": case_key,
                  "member_sha256": digest, "member_bytes": count, "role": "t1c",
                  "manifest_path": str(bundle["manifest_path"]), "manifest_sha256": bundle["manifest_sha256"],
                  "sample_index": 1, "sequence": contract.T1CE, "paper": contract.DATASET_PAPER}
        return self.write_json(bundle["receipt_path"].parent / f"{case_key}.role.json", record)

    def pair_record(self, image_path, mask_path, bundle):
        image_sha, _ = contract._sha256_file(image_path)
        mask_sha, mask_bytes = contract._sha256_file(mask_path)
        case_key = self.case_key(image_path)
        record = {"version": contract.PAIR_RECORD_VERSION, "dataset": contract.DATASET_NAME,
                  "synapse_entity": contract.SYNAPSE_ENTITY, "synapse_version": contract.SYNAPSE_VERSION,
                  "archive_md5": contract.ARCHIVE_MD5, "archive_path": str(bundle["archive_path"]),
                  "case_key": case_key, "image_member_path": bundle["members"][image_path.name],
                  "image_sha256": image_sha, "reference_member_path": bundle["members"][mask_path.name],
                  "reference_sha256": mask_sha, "reference_bytes": mask_bytes,
                  "manifest_path": str(bundle["manifest_path"]), "manifest_sha256": bundle["manifest_sha256"],
                  "sample_index": 1, "reference_role": "gtv"}
        return self.write_json(bundle["receipt_path"].parent / f"{case_key}.pair.json", record)

    def capture_with_bundle(self, path, bundle, role_path=None):
        role_path = role_path or self.role_record(path, bundle)
        return contract.capture_source_intent(path, role_record_path=role_path,
            sampling_seed=contract.HEADER_SAMPLE_SEED, sample_index=1)

    def capture(self, path):
        bundle = self.archive_bundle(path)
        role_path = self.role_record(path, bundle)
        return self.capture_with_bundle(path, bundle, role_path)

    def make_case(self, mask_path):
        bundle = self.archive_bundle(self.image_path, mask_path)
        role_path = self.role_record(self.image_path, bundle)
        intent = self.capture_with_bundle(self.image_path, bundle, role_path)
        pair_path = self.pair_record(self.image_path, mask_path, bundle)
        return bundle, intent, pair_path

    def test_source_intent_freezes_image_identity_and_verifies_actual_archive_member(self):
        geometry = contract.verify_source_intent(self.intent)
        self.assertEqual(geometry["shape_ijk"], [12, 14, 10])
        self.assertEqual(geometry["spatial_units"], "mm")
        role_path = Path(self.intent.payload["role_record"]["path"])
        role = json.loads(role_path.read_text())
        self.assertEqual(role["sequence"], contract.T1CE)
        self.assertEqual(role["member_path"], self.bundle["members"][self.image_path.name])
        self.assertNotIn("reference", self.intent.payload)
        self.assertNotIn("mask", self.intent.payload)
        array, _ = contract.read_verified_image(self.intent)
        self.assertEqual(array.shape, (12, 14, 10))
        self.assertFalse(array.flags.writeable)

    def test_modified_source_bytes_reject(self):
        with self.image_path.open("ab") as stream:
            stream.write(b"changed")
        with self.assertRaisesRegex(ValueError, "byte identity"):
            contract.verify_source_intent(self.intent)

    def test_untrusted_or_incomplete_role_and_provenance_reject(self):
        role_path = Path(self.intent.payload["role_record"]["path"])
        record = json.loads(role_path.read_text())
        record["sequence"] = "unknown"
        role_path.write_bytes(contract._json_bytes(record))
        with self.assertRaisesRegex(ValueError, "source-manifest bytes changed"):
            contract.verify_source_intent(self.intent)

    def test_role_record_must_match_exact_image_hash_and_case(self):
        other = self.write("other_t1c.nii.gz", np.arange(12 * 14 * 10, dtype=np.int16).reshape(12, 14, 10) + 1)
        bundle = self.archive_bundle(other)
        wrong = self.role_record(other, bundle)
        with self.assertRaisesRegex(ValueError, "does not bind"):
            contract.capture_source_intent(self.image_path, role_record_path=wrong, sampling_seed=7, sample_index=1)

    def test_role_record_cannot_self_assert_a_nonmember_path(self):
        record = json.loads(Path(self.intent.payload["role_record"]["path"]).read_text())
        record["member_path"] = "BraTS-MEN-RT/other/synthetic_t1c.nii.gz"
        forged = self.write_json(self.root / "forged-role.json", record)
        with self.assertRaisesRegex(ValueError, "pinned header manifest"):
            contract.capture_source_intent(self.image_path, role_record_path=forged,
                sampling_seed=contract.HEADER_SAMPLE_SEED, sample_index=1)

    def test_central_directory_entry_limit_is_checked_before_zip_parser(self):
        archive = self.root / contract.DATASET_NAME
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zipped:
            for index in range(contract.MAX_ARCHIVE_ENTRIES + 1):
                zipped.writestr(f"entry-{index:04d}.bin", b"x")
        with patch.object(contract, "ARCHIVE_BYTES", archive.stat().st_size):
            with patch.object(contract.zipfile, "ZipFile", side_effect=AssertionError("parser must not run")):
                with self.assertRaisesRegex(ValueError, "central directory exceeds"):
                    contract._verify_archive_member(archive, "entry-0000.bin", "0" * 64, 1, 0)

    def test_zip_path_swap_after_bounds_check_cannot_change_parsed_file(self):
        archive = self.bundle["archive_path"]
        replacement = self.root / "oversized-replacement.zip"
        with zipfile.ZipFile(replacement, "w", compression=zipfile.ZIP_STORED) as zipped:
            for index in range(contract.MAX_ARCHIVE_ENTRIES + 1):
                zipped.writestr(f"untrusted-{index:04d}.bin", b"x")
        real_zipfile = zipfile.ZipFile

        def swap_path_then_parse(file_or_path, *args, **kwargs):
            if not hasattr(file_or_path, "fileno"):
                raise AssertionError("ZipFile must receive the already-bounded open descriptor")
            os.replace(replacement, archive)
            return real_zipfile(file_or_path, *args, **kwargs)

        with patch.object(contract.zipfile, "ZipFile", side_effect=swap_path_then_parse):
            with self.assertRaisesRegex(ValueError, "changed while verifying|archive member bytes differ"):
                contract._verify_archive_member(archive, self.bundle["members"][self.image_path.name],
                    contract._sha256_file(self.image_path)[0], self.image_path.stat().st_size,
                    next(pair["files"]["t1c"]["zip_crc32"] for pair in json.loads(
                        self.bundle["manifest_path"].read_text())["pairs"]))

    def test_archive_duplicate_member_reject(self):
        bundle = self.archive_bundle(self.image_path,
            duplicate=(self.image_path, self.bundle["members"][self.image_path.name]))
        role_path = self.role_record(self.image_path, bundle)
        with self.assertRaisesRegex(ValueError, "exactly once"):
            self.capture_with_bundle(self.image_path, bundle, role_path)

    def test_archive_member_bytes_are_rechecked_against_zip_crc_and_hash(self):
        archive = self.bundle["archive_path"]
        with zipfile.ZipFile(archive, "r") as zipped:
            info = zipped.getinfo(self.bundle["members"][self.image_path.name])
        with archive.open("r+b") as stream:
            stream.seek(info.header_offset + 26)
            lengths = stream.read(4)
            data_offset = info.header_offset + 30 + int.from_bytes(lengths[:2], "little") + int.from_bytes(lengths[2:], "little")
            stream.seek(data_offset)
            original = stream.read(1)
            stream.seek(data_offset)
            stream.write(bytes([original[0] ^ 1]))
        with self.assertRaisesRegex(ValueError, "archive member"):
            contract.verify_source_intent(self.intent)

    def test_modified_acquisition_receipt_reject(self):
        self.bundle["receipt_path"].write_text("{}")
        with self.assertRaisesRegex(ValueError, "pinned dataset"):
            contract.verify_source_intent(self.intent)

    def test_geometry_units_forms_and_shear_reject(self):
        conflicting_qform = self.affine.copy()
        conflicting_qform[0, 3] += 1
        bad_paths = [
            self.write("synthetic_t1c.nii", np.ones((12, 14, 10), np.int16), units="unknown", subdir="unknown-units"),
            self.write("synthetic_t1c.nii", np.ones((12, 14, 10), np.int16), qform=conflicting_qform, subdir="form-conflict"),
        ]
        sheared = self.affine.copy()
        sheared[0, 0] += 0.1
        bad_paths.append(self.write("synthetic_t1c.nii", np.ones((12, 14, 10), np.int16), sheared, subdir="sheared"))
        for path in bad_paths:
            with self.subTest(path=path.parent.name), self.assertRaises(ValueError):
                self.capture(path)

    def test_nonidentity_scaling_and_64_bit_voxels_reject(self):
        scaled_image = nib.Nifti1Image(np.ones((12, 14, 10), np.int16), self.affine)
        scaled_image.header.set_xyzt_units("mm", "sec")
        scaled_image.header.set_slope_inter(2, 1)
        scaled_image.set_qform(self.affine, code=1)
        scaled_image.set_sform(self.affine, code=1)
        scaled = self.root / "scaled_t1c.nii"
        nib.save(scaled_image, scaled)
        wide = self.write("wide_t1c.nii", np.ones((12, 14, 10), np.float64))
        for path in (scaled, wide):
            with self.subTest(name=path.name), self.assertRaises(ValueError):
                self.capture(path)

    def test_corner_world_error_catches_small_rotation_over_long_axis(self):
        affine = np.eye(4)
        affine[:3, 3] = self.affine[:3, 3]
        qform = affine.copy()
        qform[0, 0] += 2e-6
        path = self.write("long_axis_t1c.nii", np.ones((1024, 2, 2), np.int16), affine, qform=qform)
        with self.assertRaisesRegex(ValueError, "world-coordinate"):
            self.capture(path)

    def test_reference_is_separate_exact_grid_binary_nonempty_and_evaluation_only(self):
        _, intent, pair_path = self.make_case(self.mask_path)
        reference = contract.bind_evaluation_reference(intent, self.mask_path, pair_record_path=pair_path)
        self.assertEqual(reference.payload["scope"], "evaluation-only")
        self.assertEqual(reference.payload["image_intent_sha256"], intent.sha256)
        self.assertEqual(reference.payload["positive_voxels"], 36)
        self.assertNotIn("reference", intent.payload)
        self.assertNotIn("mask", intent.payload)

    def test_reference_grid_mismatch_empty_and_nonbinary_reject(self):
        binary = np.zeros((12, 14, 10), np.uint8)
        binary[2, 3, 4] = 1
        shifted = self.affine.copy()
        shifted[0, 3] += 0.1
        cases = [
            self.write("synthetic_gtv.nii.gz", binary, shifted, subdir="wrong-grid"),
            self.write("synthetic_gtv.nii.gz", np.zeros_like(binary), subdir="empty"),
        ]
        nonbinary = binary.copy()
        nonbinary[2, 3, 4] = 2
        cases.append(self.write("synthetic_gtv.nii.gz", nonbinary, subdir="nonbinary"))
        for path in cases:
            _, intent, pair_path = self.make_case(path)
            with self.subTest(case=path.parent.name), self.assertRaises(ValueError):
                contract.bind_evaluation_reference(intent, path, pair_record_path=pair_path)

    def test_reference_pairing_same_case_hardlink_and_consumption_reverification(self):
        _, intent, pair_path = self.make_case(self.mask_path)
        reference = contract.bind_evaluation_reference(intent, self.mask_path, pair_record_path=pair_path)
        bad_pair = json.loads(pair_path.read_text())
        bad_pair["case_key"] = "another"
        bad_path = self.write_json(self.root / "bad-pair.json", bad_pair)
        with self.assertRaisesRegex(ValueError, "same BraTS case"):
            contract.bind_evaluation_reference(intent, self.mask_path, pair_record_path=bad_path)
        hardlink = self.root / "hardlink_gtv.nii.gz"
        hardlink.hardlink_to(self.image_path)
        with self.assertRaisesRegex(ValueError, "separate"):
            contract.bind_evaluation_reference(intent, hardlink, pair_record_path=pair_path)
        mask = self.mask_array()
        mask[3, 4, 2] = 0
        self.mask_path.unlink()
        self.write("synthetic_gtv.nii.gz", mask)
        with self.assertRaisesRegex(ValueError, "source bytes"):
            contract.read_verified_reference(reference, intent)

    def test_forged_reference_hash_and_geometry_claims_reject(self):
        _, intent, pair_path = self.make_case(self.mask_path)
        reference = contract.bind_evaluation_reference(intent, self.mask_path, pair_record_path=pair_path)
        forged_hash = reference.payload
        forged_hash["source"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "source bytes"):
            contract.read_verified_reference(contract.EvaluationReference(contract._json_bytes(forged_hash)), intent)
        forged_geometry = reference.payload
        forged_geometry["geometry"]["spacing_mm"][0] += 1
        with self.assertRaisesRegex(ValueError, "geometry claim"):
            contract.read_verified_reference(contract.EvaluationReference(contract._json_bytes(forged_geometry)), intent)

    def test_read_image_content_rejects_nan_inf_and_constant(self):
        for name, array in (("nan_t1c.nii", np.full((12, 14, 10), np.nan, np.float32)),
                            ("inf_t1c.nii", np.full((12, 14, 10), np.inf, np.float32)),
                            ("constant_t1c.nii", np.ones((12, 14, 10), np.int16))):
            path = self.write(name, array)
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "nonfinite, empty, or degenerate"):
                contract.read_verified_image(self.capture(path))

    def test_snapshot_is_fresh_and_independent_of_later_source_change(self):
        snapshot = contract.snapshot_source(self.intent, self.root / "snapshot")
        contract.verify_source_intent(snapshot)
        self.assertEqual(Path(snapshot.payload["source"]["path"]).stat().st_mode & 0o222, 0)
        with self.image_path.open("ab") as stream:
            stream.write(b"changed")
        self.assertEqual(contract.verify_source_intent(snapshot)["shape_ijk"], [12, 14, 10])

    def test_symlink_source_reject(self):
        alias = self.root / "alias.nii.gz"
        alias.symlink_to(self.image_path)
        with self.assertRaisesRegex(ValueError, "symlink"):
            contract.capture_source_intent(alias, role_record_path=self.role_path,
                sampling_seed=contract.HEADER_SAMPLE_SEED, sample_index=1)

    def test_unsafe_archive_member_paths_reject(self):
        for member in ("/absolute/file.nii.gz", "case/../file.nii.gz", "case/./file.nii.gz",
                       "case//file.nii.gz", "C:/case/file.nii.gz", "case\\file.nii.gz", "case/\x00file.nii.gz"):
            with self.subTest(member=repr(member)), self.assertRaisesRegex(ValueError, "safe archive member"):
                contract._validate_member_path(member)


if __name__ == "__main__":
    unittest.main(verbosity=2)
