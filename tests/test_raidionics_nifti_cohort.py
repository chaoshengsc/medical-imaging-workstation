"""Fixed two-case synthetic cohort; no patient payload or model asset."""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

import nibabel as nib
import numpy as np

from experiments import raidionics_nifti_cpu_adapter as adapter
from experiments import raidionics_nifti_cpu_runner as mock
from experiments import raidionics_nifti_intent as nifti
from experiments import raidionics_nifti_real_runner as real


def fixed_fixture(root, *, real_six=False):
    affine = np.diag([1.5, 1.25, 2.0, 1.0])
    paths = {}
    members = nifti.PROSPECTIVE_MEMBERS if real_six else nifti.SYNTHETIC_MEMBERS
    prefix = "BraTS-MEN-RT-Train-v2" if real_six else "Synthetic-Cohort"
    suffix = ".nii.gz" if real_six else ".nii"
    for index, key in enumerate(members, 1):
        image = np.arange(12 * 14 * 10, dtype=np.int16).reshape(12, 14, 10) + index
        mask = np.zeros((12, 14, 10), np.uint8)
        mask[2:5, 3:7, 2:5] = 1
        for role, values in (("t1c", image), ("gtv", mask)):
            path = root / f"{key}_{role}{suffix}"
            volume = nib.Nifti1Image(values, affine)
            volume.set_qform(affine, code=1)
            volume.set_sform(affine, code=1)
            volume.header.set_xyzt_units("mm", "sec")
            volume.header.set_slope_inter(1, 0)
            nib.save(volume, path)
            paths[index, role] = path
    archive = root / nifti.DATASET_NAME
    pairs = []
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zipped:
        for index, key in enumerate(members, 1):
            parent = f"{prefix}/{key}"
            files = {}
            for role in ("t1c", "gtv"):
                path = paths[index, role]
                member = f"{parent}/{path.name}"
                raw = path.read_bytes()
                info = zipfile.ZipInfo(member, date_time=(2020, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_STORED
                zipped.writestr(info, raw)
                files[role] = {"archive_entry": member, "bytes": len(raw),
                               "header": nifti._nifti_header(path) if real_six else {},
                               "local_relative_path": f"sample-{index:02d}/{path.name}" if real_six else f"{key}/{path.name}",
                               "sha256": hashlib.sha256(raw).hexdigest(),
                               "zip_crc32": zipfile.crc32(raw)}
            pairs.append({"sample_index": index, "archive_parent": parent, "files": files,
                          "geometry": {"same_shape": True, "max_affine_element_diff": 0.0,
                                       "max_corner_distance_mm": 0.0, "passed": True}})
    archive_md5 = hashlib.md5(archive.read_bytes()).hexdigest()
    archive_bytes = archive.stat().st_size
    receipt = {"status": "downloaded_verified",
               "expected": {"bytes": archive_bytes, "id": nifti.SYNAPSE_ENTITY,
                            "md5": archive_md5, "name": nifti.DATASET_NAME,
                            "version": nifti.SYNAPSE_VERSION},
               "actual_bytes": archive_bytes, "actual_md5": archive_md5,
               "pixel_decoding": False, "extracted": False}
    receipt_path = root / "acquisition.json"
    receipt_path.write_bytes(nifti._json_bytes(receipt))
    manifest = {"seed": nifti.PROSPECTIVE_SEED if real_six else nifti.SYNTHETIC_SEED,
                "sample_count": len(members),
                "budget_bytes": nifti.MAX_FILE_BYTES, "affine_atol": 1e-5,
                "corner_atol_mm": .001, "archive_id": nifti.SYNAPSE_ENTITY,
                "archive_version": nifti.SYNAPSE_VERSION, "archive_md5": archive_md5,
                "voxel_payload_read": False, "inference_run": False,
                "patient_independence_verified": False, "status": "header_geometry_passed",
                "pairs": pairs, "selected_extracted_bytes": sum(
                    entry["bytes"] for pair in pairs for entry in pair["files"].values())}
    manifest_path = root / "report.json"
    manifest_path.write_bytes(nifti._json_bytes(manifest))
    pins = (hashlib.sha256(manifest_path.read_bytes()).hexdigest(), archive_md5,
            archive_bytes, hashlib.sha256(receipt_path.read_bytes()).hexdigest())
    return paths, archive, receipt_path, manifest_path, pairs, pins


def role_record(root, fixture, index=1, *, real_six=False):
    paths, archive, receipt_path, manifest_path, pairs, pins = fixture
    path = paths[index, "t1c"]
    key = (nifti.PROSPECTIVE_MEMBERS if real_six else nifti.SYNTHETIC_MEMBERS)[index - 1]
    cohort_id = nifti.PROSPECTIVE_COHORT if real_six else nifti.SYNTHETIC_COHORT
    record = {"version": nifti.COHORT_ROLE_VERSION, "cohort_id": cohort_id,
              "dataset": nifti.DATASET_NAME, "synapse_entity": nifti.SYNAPSE_ENTITY,
              "synapse_version": nifti.SYNAPSE_VERSION, "archive_md5": pins[1],
              "archive_bytes": pins[2], "archive_path": str(archive),
              "receipt_path": str(receipt_path), "receipt_sha256": pins[3],
              "member_path": pairs[index - 1]["files"]["t1c"]["archive_entry"],
              "case_key": key, "member_sha256": pairs[index - 1]["files"]["t1c"]["sha256"],
              "member_bytes": path.stat().st_size, "role": "t1c",
              "manifest_path": str(manifest_path), "manifest_sha256": pins[0],
              "sample_index": index, "sequence": nifti.T1CE, "paper": nifti.DATASET_PAPER}
    role_path = root / f"{key}.role.json"
    role_path.write_bytes(nifti._json_bytes(record))
    return role_path


def pair_record(root, fixture, index=1, *, real_six=False):
    paths, archive, _, manifest_path, pairs, pins = fixture
    key = (nifti.PROSPECTIVE_MEMBERS if real_six else nifti.SYNTHETIC_MEMBERS)[index - 1]
    cohort_id = nifti.PROSPECTIVE_COHORT if real_six else nifti.SYNTHETIC_COHORT
    record = {"version": nifti.COHORT_PAIR_VERSION, "cohort_id": cohort_id,
              "dataset": nifti.DATASET_NAME, "synapse_entity": nifti.SYNAPSE_ENTITY,
              "synapse_version": nifti.SYNAPSE_VERSION, "archive_md5": pins[1],
              "archive_path": str(archive), "case_key": key,
              "image_member_path": pairs[index - 1]["files"]["t1c"]["archive_entry"],
              "image_sha256": pairs[index - 1]["files"]["t1c"]["sha256"],
              "reference_member_path": pairs[index - 1]["files"]["gtv"]["archive_entry"],
              "reference_sha256": pairs[index - 1]["files"]["gtv"]["sha256"],
              "reference_bytes": paths[index, "gtv"].stat().st_size,
              "manifest_path": str(manifest_path), "manifest_sha256": pins[0],
              "sample_index": index, "reference_role": "gtv"}
    path = root / f"{key}.pair.json"
    path.write_bytes(nifti._json_bytes(record))
    return path


class CohortTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir="/private/tmp"))
        self.addCleanup(shutil.rmtree, self.root)
        self.fixture = fixed_fixture(self.root)
        self.paths, self.archive, self.receipt, self.manifest, self.pairs, self.pins = self.fixture
        self.role = role_record(self.root, self.fixture)
        self.pair = pair_record(self.root, self.fixture)

    def intent(self, index=1, role=None):
        return nifti.capture_source_intent(self.paths[index, "t1c"],
            role_record_path=role or self.role, sampling_seed=nifti.SYNTHETIC_SEED,
            sample_index=index)

    def test_fixed_fixture_pins(self):
        self.assertEqual(self.pins, (nifti.SYNTHETIC_MANIFEST_SHA256,
            nifti.SYNTHETIC_ARCHIVE_MD5, nifti.SYNTHETIC_ARCHIVE_BYTES,
            nifti.SYNTHETIC_RECEIPT_SHA256))

    def test_second_cohort_and_real_gate(self):
        intent = self.intent()
        self.assertEqual(intent.cohort_id, nifti.SYNTHETIC_COHORT)
        self.assertEqual(nifti.verify_source_intent(intent)["shape_ijk"], [12, 14, 10])
        with patch.object(nifti, "_safe_file", side_effect=AssertionError("source accessed")):
            with self.assertRaisesRegex(ValueError, "synthetic cohort"):
                nifti.require_sealed_intent(intent, real=True)
            with self.assertRaisesRegex(ValueError, "synthetic cohort"):
                real.supervise_real(intent=intent, run_dir=self.root / "real", python=sys.executable)

    def test_second_cohort_mock_prepare_compute_verify(self):
        intent = self.intent()
        output = self.root / "candidate"
        result = mock.run_mock_candidate(intent, output, runtime=mock.MockCpuRuntime())
        self.assertEqual(mock.verify_mock_candidate(intent, output, result), result)
        self.assertEqual(result["runtime"]["real_forward_count"], 0)
        self.assertGreater(result["patch_count"], 0)

    def test_reference_binds_same_cohort_and_intent(self):
        intent = self.intent()
        reference = nifti.bind_evaluation_reference(intent, self.paths[1, "gtv"],
            pair_record_path=self.pair)
        self.assertGreater(int(nifti.read_verified_reference(reference, intent).sum()), 0)
        other_role = role_record(self.root, self.fixture, index=2)
        other_intent = self.intent(index=2, role=other_role)
        with self.assertRaisesRegex(ValueError, "not bound"):
            nifti.read_verified_reference(reference, other_intent)
        pair = json.loads(self.pair.read_text())
        pair["cohort_id"] = nifti.LEGACY_COHORT
        wrong = self.root / "wrong-pair.json"
        wrong.write_bytes(nifti._json_bytes(pair))
        with self.assertRaisesRegex(ValueError, "same BraTS case"):
            nifti.bind_evaluation_reference(intent, self.paths[1, "gtv"], pair_record_path=wrong)

    def test_image_bytes_and_affine_tamper_reject(self):
        intent = self.intent()
        claim = intent.payload
        claim["geometry"]["affine_ras"][0][3] += 1
        forged = nifti.NiftiSourceIntent(nifti._json_bytes(claim))
        with self.assertRaisesRegex(ValueError, "geometry differs"):
            nifti.verify_source_intent(forged)
        path = self.paths[1, "t1c"]
        raw = path.read_bytes()
        path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
        with self.assertRaisesRegex(ValueError, "byte identity"):
            nifti.verify_source_intent(intent)
        path.write_bytes(raw)
        image = nib.load(str(path))
        affine = image.affine.copy()
        affine[0, 3] += 1
        image.set_qform(affine, code=1)
        image.set_sform(affine, code=1)
        nib.save(image, path)
        with self.assertRaisesRegex(ValueError, "byte identity"):
            nifti.verify_source_intent(intent)

    def test_immutable_intent_and_context_cannot_cross_cases(self):
        first = self.intent()
        second = self.intent(index=2, role=role_record(self.root, self.fixture, index=2))
        self.assertNotEqual(first.sha256, second.sha256)
        with self.assertRaises(FrozenInstanceError):
            first.canonical_json = b"changed"
        changed = first.payload
        changed["cohort_id"] = nifti.LEGACY_COHORT
        self.assertEqual(first.cohort_id, nifti.SYNTHETIC_COHORT)
        context = adapter.NiftiComputeContext(first.sha256, mock.scientific._json_digest({}),
                                               adapter._COMPUTE_QUALIFIED)
        with patch.object(adapter, "_ACTIVE_COMPUTE_CONTEXT", context):
            with self.assertRaisesRegex(ValueError, "matching monitored"):
                adapter._check_context(second, {}, context)

    def test_old_new_role_intent_mixing_rejects_before_image_read(self):
        intent = self.intent()
        claim = intent.payload
        claim["cohort_id"] = nifti.LEGACY_COHORT
        with self.assertRaisesRegex(ValueError, "version differ"):
            nifti.NiftiSourceIntent(nifti._json_bytes(claim))
        claim = intent.payload
        claim["version"] = nifti.INTENT_VERSION
        claim.pop("cohort_id")
        with self.assertRaisesRegex(ValueError, "sampling"):
            nifti.NiftiSourceIntent(nifti._json_bytes(claim))

    def test_second_cohort_supervised_mock(self):
        intent = self.intent()
        artifacts = self.root / "artifacts"
        artifacts.mkdir()

        def command(_stage, job_path):
            return [sys.executable, "-c", "from experiments import raidionics_nifti_cpu_runner as r; "
                    "import sys; raise SystemExit(r._worker(sys.argv[1]))", str(job_path)]

        with patch.object(mock.control, "ARTIFACT_ROOT", artifacts):
            result = mock.supervise_mock(intent=intent, run_dir=artifacts / "run",
                python=sys.executable, command_factory=command, sampler=lambda *_args: 1024)
        self.assertEqual(result["status"], mock.SUCCESS, result)
        self.assertTrue(result["overall_accepted"])

    def test_second_cohort_supervised_mock_ort_contract(self):
        intent = self.intent()
        artifacts = self.root / "real-contract-artifacts"
        artifacts.mkdir()
        synthetic_zip = self.root / "synthetic-model.zip"
        with zipfile.ZipFile(synthetic_zip, "w") as archive:
            archive.writestr(real.control.MODEL_MEMBER, b"synthetic ONNX placeholder")

        def command(_stage, job_path):
            code = ("from tests.test_raidionics_nifti_real_runner import worker_test_main; "
                    "import sys; raise SystemExit(worker_test_main(sys.argv[1], sys.argv[2]))")
            return [sys.executable, "-c", code, str(job_path), str(synthetic_zip)]

        with patch.object(real.control, "ARTIFACT_ROOT", artifacts):
            result = real._supervise_contract_test(intent=intent, run_dir=artifacts / "run",
                python=sys.executable, command_factory=command, sampler=lambda *_args: 1024)
        self.assertEqual(result["status"], real.TEST_SUCCESS, result)
        self.assertTrue(result["overall_accepted"])
        candidate = result["stages"][1]["receipt"]["result"]
        self.assertEqual(candidate["runtime"]["real_session_count"], 0)
        self.assertEqual(candidate["runtime"]["real_forward_count"], 0)

    def test_cohort_declaration_rejections_precede_image_read(self):
        original_digest = nifti._sha256_file

        def metadata_only(path, *args, **kwargs):
            if Path(path).suffix in (".nii", ".gz"):
                raise AssertionError("source accessed")
            return original_digest(path, *args, **kwargs)

        cases = [("cohort_id", "unknown"), ("cohort_id", nifti.PROSPECTIVE_COHORT),
                 ("sample_index", 2), ("sample_index", True),
                 ("member_path", "Synthetic-Cohort/other/other_t1c.nii")]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                role = json.loads(self.role.read_text())
                role[field] = value
                path = self.root / "bad-role.json"
                path.write_bytes(nifti._json_bytes(role))
                with patch.object(nifti, "_sha256_file", side_effect=metadata_only):
                    with self.assertRaises(ValueError):
                        self.intent(role=path)
        with patch.object(nifti, "_sha256_file", side_effect=metadata_only):
            with self.assertRaisesRegex(ValueError, "seed"):
                nifti.capture_source_intent(self.paths[1, "t1c"], role_record_path=self.role,
                    sampling_seed=0, sample_index=1)

    def test_unknown_cohort_precedes_source_lstat(self):
        original_is_symlink = Path.is_symlink

        def metadata_only_stat(path):
            if path == self.paths[1, "t1c"]:
                raise AssertionError("source lstat before cohort rejection")
            return original_is_symlink(path)

        for cohort_id in ("unknown",):
            with self.subTest(cohort_id=cohort_id):
                role = json.loads(self.role.read_text())
                role["cohort_id"] = cohort_id
                path = self.root / "unready-role.json"
                path.write_bytes(nifti._json_bytes(role))
                with patch.object(Path, "is_symlink", metadata_only_stat):
                    with self.assertRaisesRegex(ValueError, "unknown"):
                        self.intent(role=path)

    def test_prospective_fixed_case_list_is_metadata_only(self):
        expected = ["0498", "0299", "0478", "0422", "0528", "0200"]
        for index, fragment in enumerate(expected, 1):
            image = nifti.prospective_member(index, "t1c")
            reference = nifti.prospective_member(index, "gtv")
            self.assertIn(fragment, image["member_path"])
            self.assertEqual(image["sample_index"], reference["sample_index"])
            self.assertEqual(image["seed"], nifti.PROSPECTIVE_SEED)
            self.assertEqual(image["status"], "metadata_only_proposal")
        for index, role in ((0, "t1c"), (7, "gtv"), (True, "t1c"), (1, "flair")):
            with self.assertRaises(ValueError):
                nifti.prospective_member(index, role)
        self.assertEqual(nifti._cohort_spec(nifti.PROSPECTIVE_COHORT)["manifest_sha256"],
                         nifti.PROSPECTIVE_MANIFEST_SHA256)


class SealedRealSixRouteTests(unittest.TestCase):
    """Exercise production cohort binding with synthetic bytes and test ORT only."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir="/private/tmp"))
        self.addCleanup(shutil.rmtree, self.root)
        self.fixture = fixed_fixture(self.root, real_six=True)
        self.paths, _, _, _, self.pairs, pins = self.fixture
        entries = tuple(tuple((pair["files"][role]["bytes"], pair["files"][role]["zip_crc32"])
                              for role in ("t1c", "gtv")) for pair in self.pairs)
        hashes = tuple(tuple(pair["files"][role]["sha256"] for role in ("t1c", "gtv"))
                       for pair in self.pairs)
        for name, value in (
            ("PROSPECTIVE_MANIFEST_SHA256", pins[0]),
            ("PROSPECTIVE_ENTRY_METADATA", entries),
            ("PROSPECTIVE_MEMBER_SHA256", hashes),
            ("ARCHIVE_MD5", pins[1]), ("ARCHIVE_BYTES", pins[2]),
            ("ACQUISITION_RECEIPT_SHA256", pins[3]),
        ):
            active = patch.object(nifti, name, value)
            active.start()
            self.addCleanup(active.stop)
        self.role = role_record(self.root, self.fixture, real_six=True)
        self.pair = pair_record(self.root, self.fixture, real_six=True)

    def intent(self, index=1, role=None):
        return nifti.capture_source_intent(self.paths[index, "t1c"],
            role_record_path=role or self.role, sampling_seed=nifti.PROSPECTIVE_SEED,
            sample_index=index)

    def test_six_exact_members_bind_source_reference_and_real_gate(self):
        for index in range(1, 7):
            role = self.role if index == 1 else role_record(self.root, self.fixture, index, real_six=True)
            intent = self.intent(index, role)
            self.assertEqual(intent.cohort_id, nifti.PROSPECTIVE_COHORT)
            self.assertEqual(intent.payload["version"], nifti.COHORT_INTENT_VERSION)
            self.assertEqual(nifti.verify_source_intent(intent)["shape_ijk"], [12, 14, 10])
            self.assertFalse(nifti.require_sealed_intent(intent, real=True)["synthetic"])
            pair = self.pair if index == 1 else pair_record(self.root, self.fixture, index, real_six=True)
            reference = nifti.bind_evaluation_reference(intent, self.paths[index, "gtv"],
                pair_record_path=pair)
            self.assertGreater(int(nifti.read_verified_reference(reference, intent).sum()), 0)

    def test_wrong_real_manifest_member_seed_and_cohort_precede_source_read(self):
        original_digest = nifti._sha256_file

        def metadata_only(path, *args, **kwargs):
            if Path(path).name.endswith((".nii", ".nii.gz")):
                raise AssertionError("source accessed")
            return original_digest(path, *args, **kwargs)

        for field, value in (("manifest_sha256", "0" * 64),
                             ("member_path", "BraTS-MEN-RT-Train-v2/other/other_t1c.nii.gz"),
                             ("sample_index", 2), ("cohort_id", nifti.SYNTHETIC_COHORT)):
            with self.subTest(field=field):
                record = json.loads(self.role.read_text())
                record[field] = value
                wrong = self.root / "wrong-real-role.json"
                wrong.write_bytes(nifti._json_bytes(record))
                with patch.object(nifti, "_sha256_file", side_effect=metadata_only):
                    with self.assertRaises(ValueError):
                        self.intent(role=wrong)
        with patch.object(nifti, "_sha256_file", side_effect=metadata_only):
            with self.assertRaisesRegex(ValueError, "seed"):
                nifti.capture_source_intent(self.paths[1, "t1c"], role_record_path=self.role,
                    sampling_seed=0, sample_index=1)

    def test_real_six_mock_ort_supervision_keeps_real_counts_zero(self):
        intent = self.intent()
        artifacts = self.root / "contract-artifacts"
        artifacts.mkdir()
        synthetic_zip = self.root / "synthetic-model.zip"
        with zipfile.ZipFile(synthetic_zip, "w") as archive:
            archive.writestr(real.control.MODEL_MEMBER, b"synthetic ONNX placeholder")
        names = ("PROSPECTIVE_MANIFEST_SHA256", "PROSPECTIVE_ENTRY_METADATA",
                 "PROSPECTIVE_MEMBER_SHA256", "ARCHIVE_MD5", "ARCHIVE_BYTES",
                 "ACQUISITION_RECEIPT_SHA256")
        setup = "\n".join(f"nifti.{name} = {getattr(nifti, name)!r}" for name in names)

        def command(_stage, job_path):
            code = ("from experiments import raidionics_nifti_intent as nifti\n" + setup
                    + "\nfrom tests.test_raidionics_nifti_real_runner import worker_test_main\n"
                    + "import sys\nraise SystemExit(worker_test_main(sys.argv[1], sys.argv[2]))")
            return [sys.executable, "-c", code, str(job_path), str(synthetic_zip)]

        with patch.object(real.control, "ARTIFACT_ROOT", artifacts):
            result = real._supervise_contract_test(intent=intent, run_dir=artifacts / "run",
                python=sys.executable, command_factory=command, sampler=lambda *_args: 1024)
        self.assertEqual(result["status"], real.TEST_SUCCESS, result)
        self.assertTrue(result["overall_accepted"])
        runtime = result["stages"][1]["receipt"]["result"]["runtime"]
        self.assertEqual((runtime["real_session_count"], runtime["real_forward_count"]), (0, 0))


if __name__ == "__main__":
    unittest.main()
