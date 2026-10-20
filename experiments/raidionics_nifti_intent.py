"""Research-only NIfTI source contracts for fixed BraTS-MEN-RT cohorts.

The image intent is independent of the product DICOM admission path. The GTV
reference is bound separately and can never be part of the model input intent.
The legacy three exact image/GTV members remain pinned by a prior header report.
A second pinned synthetic cohort exercises the protocol. The prospective six
require a separate sealed header report. No model is run here.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import stat
import struct
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MAX_FILE_BYTES = 1024**3
MAX_METADATA_BYTES = 1024**2
MAX_ARCHIVE_ENTRIES = 2048
MAX_CENTRAL_DIRECTORY_BYTES = 1024**2
MAX_VOXELS = 64 * 1024**2
AXIS_LIMIT = 1024
AFFINE_ATOL_MM = 1e-5
WORLD_ATOL_MM = 1e-3
INTENT_VERSION = "raidionics-nifti-source-intent-v1"
REFERENCE_VERSION = "raidionics-nifti-evaluation-reference-v1"
ROLE_RECORD_VERSION = "brats-men-rt-role-record-v2"
PAIR_RECORD_VERSION = "brats-men-rt-pair-record-v2"
COHORT_INTENT_VERSION = "raidionics-nifti-source-intent-v2"
COHORT_ROLE_VERSION = "brats-men-rt-role-record-v3"
COHORT_PAIR_VERSION = "brats-men-rt-pair-record-v3"
LEGACY_COHORT = "brats-men-rt-development-three-20260930"
PROSPECTIVE_COHORT = "brats-men-rt-prospective-six-20261020"
SYNTHETIC_COHORT = "synthetic-nifti-cohort-two-v1"
# The case-list proposal remains a separate metadata-only record. The header
# report below seals the exact six image/reference members for this contract.
PROSPECTIVE_METADATA_SHA256 = "ebad6f88554abd9876d4afe6a811033df9cfefd1ab0496f55f5ac6cd6541554b"
PROSPECTIVE_MANIFEST_SHA256 = "b9e2b36867a9c89c8c60a49406d304c44427005b369d071dd0e9094dd1c8fb90"
PROSPECTIVE_SEED = 20261020
PROSPECTIVE_MEMBERS = (
    "BraTS-MEN-RT-0498-1", "BraTS-MEN-RT-0299-1", "BraTS-MEN-RT-0478-1",
    "BraTS-MEN-RT-0422-1", "BraTS-MEN-RT-0528-1", "BraTS-MEN-RT-0200-1",
)
PROSPECTIVE_ENTRY_METADATA = (
    ((39260392, 3112457056), (71481, 3137276496)),
    ((37484339, 2298245703), (110542, 2766874770)),
    ((18730559, 2742407223), (124591, 2504541025)),
    ((4120916, 4140956973), (19583, 4133051502)),
    ((3932876, 2692190452), (18111, 968675119)),
    ((3773434, 1045660012), (18472, 184219787)),
)
PROSPECTIVE_MEMBER_SHA256 = (
    ("4453cfe09865ca320b5f63a379ea7dc08b459817930565a334608a843382a789",
     "f96b1873d733f8bcddaad5a638e2e2072befef1d139f9e10f65a85df39ee69e0"),
    ("9e863d4df8420f8a5c2b93d8062c3c94bf6a44d15b8e2a7e6cb2db0c0f7cf82c",
     "f4115831c07a7ec5eb3f15113cab731bd494ca3547ddc49b58a9dfbbe2d133b6"),
    ("682e75ce8acaa1d4c990a47df4b8fd1e7f9525ec6f69a157b2b382c05da80eb0",
     "721a4bc510b1f20d29d4ff549bf4d55bb54e5705c449cfe616cb52aa86c91928"),
    ("f8366ef50a37396f3dc485756da948b67c27e4713d10a8062d109676206ad53d",
     "158ef469c2f89be57b24cfddbdc4230c1105b8d1c232208414b0c01a83e03fd4"),
    ("ee75f70310901dc356645487cfe9576e91d2f8ebec4cf989b4ad7bf6f149b852",
     "53c8b9fe1879f363733acae82a210df23248b29176b57582eb5f34321f773f01"),
    ("f88baf492757547ba0cf7ceb10c9d15079d559e3770635e68a90bad3509e5e56",
     "7190468637d183e55216d591e793f86311c72b08f75a3f034f26c2b1a8a2e758"),
)
# A fixed, synthetic-only fixture. These pins are filled from deterministic
# NIfTI/ZIP bytes in tests; they are never accepted by the real CPU path.
SYNTHETIC_MANIFEST_SHA256 = "45cf8e4bcb34336d505fe505b265758f57681e78568be9d303bfee11ab15d6fa"
SYNTHETIC_ARCHIVE_MD5 = "6e25c54c4e10581d4b0ce3cfc926fb57"
SYNTHETIC_ARCHIVE_BYTES = 12342
SYNTHETIC_RECEIPT_SHA256 = "4544201af38681f483396c4a124bb8614e05faf2c696400d44aad4e072c748e8"
SYNTHETIC_SEED = 20261021
SYNTHETIC_MEMBERS = ("Synthetic-Cohort-001", "Synthetic-Cohort-002")
T1CE = "contrast-enhanced-t1-weighted"
DATASET_NAME = "BraTS2024-MEN-RT-TrainingData.zip"
SYNAPSE_ENTITY = "syn60085033"
SYNAPSE_VERSION = 2
ARCHIVE_MD5 = "5bd14a6794e5874b6dd2a09a64795a4c"
ARCHIVE_BYTES = 11_311_988_527
ACQUISITION_RECEIPT_SHA256 = "5edd9106b1e6156b72975c58710e9fceea354126c0ea51d163427a6972731d28"
HEADER_MANIFEST_SHA256 = "51cf09d410484ef50ba788ec9fb98c630fc7afa5da7d47b01583b66e0e494501"
HEADER_SAMPLE_SEED = 20260930
HEADER_SAMPLE_COUNT = 3
DATASET_PAPER = "https://pmc.ncbi.nlm.nih.gov/articles/PMC12948943/"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _json_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _sha256_file(path, limit=MAX_FILE_BYTES):
    digest = hashlib.sha256()
    count = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024**2), b""):
            count += len(block)
            if count > limit:
                raise ValueError("file exceeds bounded byte limit")
            digest.update(block)
    return digest.hexdigest(), count


def _safe_file(value, *, metadata=False):
    path = Path(value)
    is_nifti = path.name.lower().endswith((".nii", ".nii.gz"))
    limit = MAX_METADATA_BYTES if metadata else MAX_FILE_BYTES
    if (not path.is_absolute() or path.is_symlink() or any(parent.is_symlink() for parent in path.parents)
            or not path.is_file() or (not metadata and not is_nifti)
            or path.stat().st_size <= 0 or path.stat().st_size > limit):
        raise ValueError("bounded absolute file without symlink required")
    return path


def _safe_archive(value, cohort_id=LEGACY_COHORT):
    spec = _cohort_spec(cohort_id)
    path = Path(value)
    if (not path.is_absolute() or path.is_symlink() or any(parent.is_symlink() for parent in path.parents)
            or path.name != DATASET_NAME or not path.is_file() or path.stat().st_size != spec["archive_bytes"]):
        raise ValueError("fixed verified BraTS-MEN-RT archive required")
    return path


def _file_stamp(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _corner_world_error(affine_a, affine_b, shape_ijk):
    import numpy as np

    shape = tuple(shape_ijk)
    corners = np.array([(i, j, k, 1.) for i in (0, shape[0] - 1)
                        for j in (0, shape[1] - 1) for k in (0, shape[2] - 1)], dtype=np.float64).T
    world_a = (np.asarray(affine_a, dtype=np.float64) @ corners)[:3]
    world_b = (np.asarray(affine_b, dtype=np.float64) @ corners)[:3]
    return float(np.max(np.linalg.norm(world_a - world_b, axis=0)))


def _nifti_header(path):
    import nibabel as nib
    import numpy as np

    image = nib.load(str(path), mmap=False)
    shape = image.shape
    if (len(shape) != 3 or any(type(size) is not int or size < 2 or size > AXIS_LIMIT for size in shape)
            or math.prod(shape) > MAX_VOXELS):
        raise ValueError("bounded nondegenerate 3D NIfTI required")
    if image.header.get_xyzt_units()[0] != "mm":
        raise ValueError("NIfTI spatial units must be mm")
    qform, qcode = image.get_qform(coded=True)
    sform, scode = image.get_sform(coded=True)
    if qcode <= 0 or scode <= 0:
        raise ValueError("coded qform and sform are both required")
    affine = np.asarray(image.affine, dtype=np.float64)
    qform = np.asarray(qform, dtype=np.float64)
    sform = np.asarray(sform, dtype=np.float64)
    if any(matrix.shape != (4, 4) or not np.isfinite(matrix).all() for matrix in (affine, qform, sform)):
        raise ValueError("finite 4x4 NIfTI affine required")
    if (not np.allclose(affine[3], (0, 0, 0, 1), atol=1e-10, rtol=0)
            or _corner_world_error(qform, sform, shape) > WORLD_ATOL_MM
            or _corner_world_error(affine, sform, shape) > WORLD_ATOL_MM):
        raise ValueError("NIfTI forms disagree beyond the world-coordinate tolerance")
    linear = affine[:3, :3]
    spacing = np.linalg.norm(linear, axis=0)
    normalized = linear / spacing
    if (np.any(~np.isfinite(spacing)) or np.any(spacing <= 0)
            or not math.isfinite(float(np.linalg.det(linear))) or abs(float(np.linalg.det(linear))) < 1e-12
            or not np.allclose(normalized.T @ normalized, np.eye(3), atol=1e-7, rtol=0)):
        raise ValueError("singular or sheared NIfTI geometry is outside the frozen pipeline")
    slope = float(image.dataobj.slope)
    intercept = float(image.dataobj.inter)
    if not math.isfinite(slope) or not math.isfinite(intercept) or (slope, intercept) != (1.0, 0.0):
        raise ValueError("nonidentity NIfTI intensity scaling is unsupported")
    dtype = np.dtype(image.get_data_dtype())
    if dtype.kind not in "ifu" or dtype.itemsize > 4:
        raise ValueError("unsupported NIfTI stored dtype")
    return {
        "shape_ijk": list(shape), "dtype": dtype.str, "spatial_units": "mm",
        "time_units": image.header.get_xyzt_units()[1], "qform_code": int(qcode), "sform_code": int(scode),
        "affine_ras": affine.tolist(), "axis_codes": list(nib.aff2axcodes(affine)),
        "spacing_mm": spacing.tolist(), "slope": slope, "intercept": intercept,
    }


def _read_record(record_path):
    path = _safe_file(record_path, metadata=True)
    before = _file_stamp(path)
    digest, count = _sha256_file(path, MAX_METADATA_BYTES)
    try:
        value = json.loads(path.read_text())
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("source record must be JSON") from error
    after_digest, after = _sha256_file(path, MAX_METADATA_BYTES), _file_stamp(path)
    if before != after or after_digest[0] != digest or type(value) is not dict:
        raise ValueError("source record changed or is not an object")
    return value, {"path": str(path), "bytes": count, "sha256": digest}


def _validate_member_path(member_path):
    if type(member_path) is not str:
        raise ValueError("safe archive member path required")
    parsed = PurePosixPath(member_path)
    raw_parts = member_path.split("/")
    if (parsed.is_absolute() or not parsed.parts or member_path != parsed.as_posix()
            or "\\" in member_path or "\x00" in member_path
            or raw_parts[0].endswith(":") or any(part in ("", ".", "..") for part in raw_parts)):
        raise ValueError("safe archive member path required")
    return parsed


def _cohort_spec(cohort_id):
    """Return only code-pinned sealed identities; callers cannot supply pins."""
    if cohort_id == LEGACY_COHORT:
        return {"id": cohort_id, "manifest_sha256": HEADER_MANIFEST_SHA256,
                "seed": HEADER_SAMPLE_SEED, "count": HEADER_SAMPLE_COUNT,
                "archive_md5": ARCHIVE_MD5, "archive_bytes": ARCHIVE_BYTES,
                "receipt_sha256": ACQUISITION_RECEIPT_SHA256, "members": None,
                "member_parent_prefix": None, "v2": False, "synthetic": False}
    if cohort_id == SYNTHETIC_COHORT:
        return {"id": cohort_id, "manifest_sha256": SYNTHETIC_MANIFEST_SHA256,
                "seed": SYNTHETIC_SEED, "count": len(SYNTHETIC_MEMBERS),
                "archive_md5": SYNTHETIC_ARCHIVE_MD5, "archive_bytes": SYNTHETIC_ARCHIVE_BYTES,
                "receipt_sha256": SYNTHETIC_RECEIPT_SHA256,
                "members": SYNTHETIC_MEMBERS, "member_parent_prefix": "Synthetic-Cohort",
                "v2": True, "synthetic": True}
    if cohort_id == PROSPECTIVE_COHORT:
        return {"id": cohort_id, "manifest_sha256": PROSPECTIVE_MANIFEST_SHA256,
                "seed": PROSPECTIVE_SEED, "count": len(PROSPECTIVE_MEMBERS),
                "archive_md5": ARCHIVE_MD5, "archive_bytes": ARCHIVE_BYTES,
                "receipt_sha256": ACQUISITION_RECEIPT_SHA256,
                "members": PROSPECTIVE_MEMBERS,
                "member_parent_prefix": "BraTS-MEN-RT-Train-v2",
                "v2": True, "synthetic": False}
    raise ValueError("unknown NIfTI cohort")


def prospective_member(sample_index, role):
    """Inspect one metadata-only frozen member; this grants no source access."""
    if type(sample_index) is not int or sample_index not in range(1, 7) or role not in ("t1c", "gtv"):
        raise ValueError("unknown prospective cohort index or role")
    key = PROSPECTIVE_MEMBERS[sample_index - 1]
    size, crc32 = PROSPECTIVE_ENTRY_METADATA[sample_index - 1][0 if role == "t1c" else 1]
    return {"cohort_id": PROSPECTIVE_COHORT, "status": "metadata_only_proposal",
            "seed": PROSPECTIVE_SEED, "sample_index": sample_index,
            "archive_parent": f"BraTS-MEN-RT-Train-v2/{key}",
            "member_path": f"BraTS-MEN-RT-Train-v2/{key}/{key}_{role}.nii.gz",
            "role": role, "bytes": size, "zip_crc32": crc32,
            "metadata_sha256": PROSPECTIVE_METADATA_SHA256}


def verify_prospective_metadata(metadata_path):
    """Validate the frozen case list only; never open an image or GTV member."""
    record, claim = _read_record(metadata_path)
    if (claim["sha256"] != PROSPECTIVE_METADATA_SHA256
            or record.get("status") != "metadata_only_proposal_not_executable"
            or type(record.get("seed")) is not int or record["seed"] != PROSPECTIVE_SEED
            or type(record.get("sample_count")) is not int or record["sample_count"] != 6
            or record.get("source_archive_entity") != SYNAPSE_ENTITY
            or record.get("version") != SYNAPSE_VERSION
            or record.get("archive_md5") != ARCHIVE_MD5
            or type(record.get("cases")) is not list or len(record["cases"]) != 6):
        raise ValueError("prospective cohort metadata is not the frozen unsealed proposal")
    for index, case in enumerate(record["cases"], 1):
        if (type(case) is not dict or type(case.get("prospective_index")) is not int
                or case["prospective_index"] != index
                or case.get("archive_parent") != prospective_member(index, "t1c")["archive_parent"]
                or type(case.get("members")) is not list or len(case["members"]) != 2):
            raise ValueError("prospective cohort member index differs")
        entries = {entry.get("name"): entry for entry in case["members"] if type(entry) is dict}
        for role in ("t1c", "gtv"):
            expected = prospective_member(index, role)
            entry = entries.get(expected["member_path"])
            if (type(entry) is not dict or entry.get("bytes") != expected["bytes"]
                    or entry.get("crc32") != expected["zip_crc32"]):
                raise ValueError("prospective cohort member declaration differs")
    return {"cohort_id": PROSPECTIVE_COHORT, "status": "metadata_only_proposal",
            "seed": PROSPECTIVE_SEED, "sample_count": 6, "metadata_sha256": claim["sha256"]}


def _verify_header_manifest(manifest_path, cohort_id=LEGACY_COHORT):
    """Load only a code-pinned header audit and its exact cohort membership."""
    spec = _cohort_spec(cohort_id)
    manifest, claim = _read_record(manifest_path)
    keys = {"seed", "sample_count", "budget_bytes", "affine_atol", "corner_atol_mm", "archive_id",
            "archive_version", "archive_md5", "voxel_payload_read", "inference_run",
            "patient_independence_verified", "status", "pairs", "selected_extracted_bytes"}
    if (claim["sha256"] != spec["manifest_sha256"] or set(manifest) != keys
            or type(manifest["seed"]) is not int or manifest["seed"] != spec["seed"]
            or type(manifest["sample_count"]) is not int or manifest["sample_count"] != spec["count"]
            or manifest["budget_bytes"] != MAX_FILE_BYTES or manifest["archive_id"] != SYNAPSE_ENTITY
            or manifest["archive_version"] != SYNAPSE_VERSION or manifest["archive_md5"] != spec["archive_md5"]
            or manifest["voxel_payload_read"] is not False or manifest["inference_run"] is not False
            or manifest["patient_independence_verified"] is not False
            or manifest["status"] != "header_geometry_passed"
            or type(manifest["pairs"]) is not list or len(manifest["pairs"]) != spec["count"]):
        raise ValueError("fixed cohort header manifest is not the pinned report")
    seen_samples, seen_members = set(), set()
    pair_keys = {"sample_index", "archive_parent", "files", "geometry"}
    file_keys = {"archive_entry", "bytes", "header", "local_relative_path", "sha256", "zip_crc32"}
    for pair in manifest["pairs"]:
        geometry = pair.get("geometry") if isinstance(pair, dict) else None
        if (not isinstance(pair, dict) or set(pair) != pair_keys or type(pair["sample_index"]) is not int
                or pair["sample_index"] not in range(1, spec["count"] + 1) or pair["sample_index"] in seen_samples
                or not isinstance(geometry, dict)
                or set(geometry) != {"same_shape", "max_affine_element_diff", "max_corner_distance_mm", "passed"}
                or geometry.get("same_shape") is not True or geometry.get("passed") is not True
                or type(geometry.get("max_affine_element_diff")) not in (int, float)
                or not math.isfinite(geometry["max_affine_element_diff"]) or geometry["max_affine_element_diff"] < 0
                or type(geometry.get("max_corner_distance_mm")) not in (int, float)
                or not math.isfinite(geometry["max_corner_distance_mm"]) or geometry["max_corner_distance_mm"] < 0
                or not isinstance(pair["files"], dict) or set(pair["files"]) != {"t1c", "gtv"}):
            raise ValueError("header manifest pair identity or geometry is malformed")
        seen_samples.add(pair["sample_index"])
        parent = _validate_member_path(pair["archive_parent"])
        if parent.as_posix() != pair["archive_parent"]:
            raise ValueError("header manifest archive parent is not canonical")
        if spec["members"] is not None:
            expected_key = spec["members"][pair["sample_index"] - 1]
            if parent.as_posix() != f"{spec['member_parent_prefix']}/{expected_key}":
                raise ValueError("cohort member differs from fixed index")
        for role in ("t1c", "gtv"):
            entry = pair["files"][role]
            if not isinstance(entry, dict) or set(entry) != file_keys:
                raise ValueError("header manifest member entry is malformed")
            member = _validate_member_path(entry["archive_entry"])
            local = _validate_member_path(entry["local_relative_path"])
            suffixes = ("_t1c.nii.gz", "_t1c.nii") if role == "t1c" else ("_gtv.nii.gz", "_gtv.nii")
            if (member.as_posix() != entry["archive_entry"] or member.parent != parent
                    or local.name != member.name or not member.name.lower().endswith(suffixes)
                    or type(entry["bytes"]) is not int or not 0 < entry["bytes"] <= MAX_FILE_BYTES
                    or type(entry["zip_crc32"]) is not int or not 0 <= entry["zip_crc32"] <= 0xffffffff
                    or type(entry["sha256"]) is not str or not _SHA256.fullmatch(entry["sha256"])
                    or not isinstance(entry["header"], dict) or entry["archive_entry"] in seen_members):
                raise ValueError("header manifest member identity or bounds are invalid")
            if cohort_id == PROSPECTIVE_COHORT:
                expected = prospective_member(pair["sample_index"], role)
                expected_sha = PROSPECTIVE_MEMBER_SHA256[pair["sample_index"] - 1][
                    0 if role == "t1c" else 1]
                header = entry["header"]
                if (entry["archive_entry"] != expected["member_path"]
                        or entry["bytes"] != expected["bytes"]
                        or entry["zip_crc32"] != expected["zip_crc32"]
                        or entry["sha256"] != expected_sha
                        or set(header) != {"shape_ijk", "dtype", "spatial_units", "time_units",
                                           "qform_code", "sform_code", "affine_ras", "axis_codes",
                                           "spacing_mm", "slope", "intercept"}
                        or type(header["shape_ijk"]) is not list
                        or type(header["affine_ras"]) is not list):
                    raise ValueError("prospective header member differs from sealed allowlist")
            seen_members.add(entry["archive_entry"])
    if seen_samples != set(range(1, spec["count"] + 1)) or len(seen_members) != 2 * spec["count"]:
        raise ValueError("header manifest must uniquely describe the fixed image/GTV pairs")
    return manifest, claim


def _manifest_pair(manifest, sample_index):
    matches = [pair for pair in manifest["pairs"] if pair["sample_index"] == sample_index]
    if len(matches) != 1:
        raise ValueError("sample index is not uniquely present in the pinned header manifest")
    return matches[0]


def _verify_sealed_geometry(geometry, entry, cohort_id):
    """The six-case header report binds the source grid before voxel decode."""
    if cohort_id == PROSPECTIVE_COHORT:
        expected = entry["header"]
        if (geometry["shape_ijk"] != expected["shape_ijk"]
                or geometry["affine_ras"] != expected["affine_ras"]):
            raise ValueError("NIfTI header differs from sealed cohort geometry")


def _zip_directory_bounds(path):
    """Bound the central directory on the same open file used by ZipFile."""
    if not hasattr(path, "fileno"):
        with Path(path).open("rb") as stream:
            return _zip_directory_bounds(stream)
    stream = path
    opened_position = stream.tell()
    size = os.fstat(stream.fileno()).st_size
    tail_size = min(size, 22 + 65535 + 20 + 56 + 1024)
    try:
        stream.seek(size - tail_size)
        tail = stream.read(tail_size)
    finally:
        stream.seek(opened_position)
    eocd_relative = tail.rfind(b"PK\x05\x06")
    if eocd_relative < 0 or len(tail) - eocd_relative < 22:
        raise ValueError("bounded ZIP end directory is required")
    eocd_absolute = size - tail_size + eocd_relative
    _, disk, directory_disk, disk_entries, total_entries, directory_bytes, directory_offset, comment_bytes = struct.unpack(
        "<4s4H2LH", tail[eocd_relative:eocd_relative + 22])
    if eocd_relative + 22 + comment_bytes != len(tail) or disk != 0 or directory_disk != 0:
        raise ValueError("multi-disk or malformed ZIP directory is unsupported")
    zip64 = (disk_entries == 0xffff or total_entries == 0xffff or directory_bytes == 0xffffffff
             or directory_offset == 0xffffffff)
    if zip64:
        locator_absolute = eocd_absolute - 20
        if locator_absolute < 0:
            raise ValueError("ZIP64 locator is missing")
        stream.seek(locator_absolute)
        locator = stream.read(20)
        if len(locator) != 20:
            raise ValueError("ZIP64 locator is truncated")
        signature, locator_disk, zip64_offset, disks = struct.unpack("<4sLQL", locator)
        if signature != b"PK\x06\x07" or locator_disk != 0 or disks != 1 or zip64_offset + 56 > locator_absolute:
            raise ValueError("ZIP64 locator is invalid")
        stream.seek(zip64_offset)
        record = stream.read(56)
        if len(record) != 56:
            raise ValueError("ZIP64 end directory is truncated")
        signature, record_bytes, _, _, disk64, directory_disk64, disk_entries64, total_entries64, directory_bytes64, directory_offset64 = struct.unpack(
            "<4sQ2H2L4Q", record)
        if (signature != b"PK\x06\x06" or record_bytes < 44 or record_bytes > MAX_CENTRAL_DIRECTORY_BYTES
                or zip64_offset + 12 + record_bytes != locator_absolute or disk64 != 0 or directory_disk64 != 0
                or disk_entries64 != total_entries64):
            raise ValueError("ZIP64 end directory is invalid")
        if ((disk_entries != 0xffff and disk_entries != disk_entries64)
                or (total_entries != 0xffff and total_entries != total_entries64)
                or (directory_bytes != 0xffffffff and directory_bytes != directory_bytes64)
                or (directory_offset != 0xffffffff and directory_offset != directory_offset64)):
            raise ValueError("ZIP and ZIP64 directory claims disagree")
        total_entries, directory_bytes, directory_offset = total_entries64, directory_bytes64, directory_offset64
        directory_end = zip64_offset
    else:
        if disk_entries != total_entries:
            raise ValueError("split ZIP archives are unsupported")
        directory_end = eocd_absolute
    if (total_entries > MAX_ARCHIVE_ENTRIES or directory_bytes > MAX_CENTRAL_DIRECTORY_BYTES
            or directory_offset + directory_bytes != directory_end):
        raise ValueError("ZIP central directory exceeds fixed parsing bounds")
    stream.seek(opened_position)
    return total_entries


def _stream_stamp(stream):
    value = os.fstat(stream.fileno())
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def _verify_acquisition_receipt(archive_path, receipt_path, cohort_id=LEGACY_COHORT):
    """Check the pinned local acquisition receipt; selected member bytes are checked separately."""
    spec = _cohort_spec(cohort_id)
    archive = _safe_archive(archive_path, cohort_id)
    receipt = _safe_file(receipt_path, metadata=True)
    expected_receipt = archive.parent / "acquisition.json"
    if archive.name != DATASET_NAME or receipt != expected_receipt:
        raise ValueError("fixed BraTS-MEN-RT archive and adjacent receipt required")
    value, receipt_claim = _read_record(receipt)
    receipt_digest, receipt_bytes = receipt_claim["sha256"], receipt_claim["bytes"]
    expected = {"bytes": spec["archive_bytes"], "id": SYNAPSE_ENTITY, "md5": spec["archive_md5"],
                "name": DATASET_NAME, "version": SYNAPSE_VERSION}
    actual = value.get("actual_bytes") if isinstance(value, dict) else None
    expected_bytes = value.get("expected", {}).get("bytes") if isinstance(value, dict) and isinstance(value.get("expected"), dict) else None
    if (receipt_digest != spec["receipt_sha256"] or receipt_bytes > MAX_METADATA_BYTES
            or not isinstance(value, dict) or value.get("status") != "downloaded_verified"
            or value.get("expected") != expected or type(expected_bytes) is not int
            or expected_bytes != spec["archive_bytes"] or type(actual) is not int or actual != spec["archive_bytes"]
            or value.get("actual_md5") != spec["archive_md5"] or value.get("pixel_decoding") is not False
            or value.get("extracted") is not False or archive.stat().st_size != spec["archive_bytes"]):
        raise ValueError("local acquisition receipt or archive identity is not the pinned dataset")
    return receipt_digest, receipt_bytes


def _verify_archive_member(archive_path, member_path, expected_sha, expected_bytes, expected_crc32,
                           cohort_id=LEGACY_COHORT):
    """Stream-check one exact, unique, safe ZIP member; never extract it."""
    archive = _safe_archive(archive_path, cohort_id)
    member = _validate_member_path(member_path)
    if type(expected_sha) is not str or not _SHA256.fullmatch(expected_sha):
        raise ValueError("archive member SHA-256 required")
    if type(expected_bytes) is not int or not 0 < expected_bytes <= MAX_FILE_BYTES:
        raise ValueError("bounded archive member size required")
    if type(expected_crc32) is not int or not 0 <= expected_crc32 <= 0xffffffff:
        raise ValueError("archive member CRC required")
    before = _file_stamp(archive)
    digest = hashlib.sha256()
    count = 0
    try:
        fd = os.open(archive, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as archive_stream:
            if _stream_stamp(archive_stream) != before:
                raise ValueError("archive changed while opening the fixed path")
            expected_entries = _zip_directory_bounds(archive_stream)
            with zipfile.ZipFile(archive_stream, "r") as zipped:
                inventory = zipped.infolist()
                if len(inventory) != expected_entries:
                    raise ValueError("archive central-directory count changed during parsing")
                matches = [info for info in inventory if info.filename == member.as_posix()]
                if len(matches) != 1:
                    raise ValueError("archive member path must occur exactly once")
                info = matches[0]
                mode = (info.external_attr >> 16) & 0o170000
                if (info.is_dir() or info.flag_bits & 0x1 or mode == stat.S_IFLNK
                        or info.file_size != expected_bytes or info.file_size > MAX_FILE_BYTES
                        or info.CRC != expected_crc32):
                    raise ValueError("archive member type or size is unsupported")
                with zipped.open(info, "r") as member_stream:
                    for block in iter(lambda: member_stream.read(1024**2), b""):
                        count += len(block)
                        if count > MAX_FILE_BYTES:
                            raise ValueError("archive member exceeds bounded byte limit")
                        digest.update(block)
            if _stream_stamp(archive_stream) != before:
                raise ValueError("opened archive changed while verifying a member")
    except (OSError, EOFError, zipfile.BadZipFile, RuntimeError, zlib.error) as error:
        raise ValueError("archive member could not be verified") from error
    if (before != _file_stamp(archive) or count != expected_bytes or digest.hexdigest() != expected_sha):
        raise ValueError("archive member bytes differ from the frozen source")
    return count


def _role_cohort(record):
    if type(record) is not dict:
        raise ValueError("complete archive-bound role record required")
    if record.get("version") == ROLE_RECORD_VERSION and "cohort_id" not in record:
        return LEGACY_COHORT
    if record.get("version") == COHORT_ROLE_VERSION:
        cohort_id = record.get("cohort_id")
        spec = _cohort_spec(cohort_id)
        if not spec["v2"]:
            raise ValueError("unrecognized sealed v2 cohort")
        return cohort_id
    raise ValueError("unsupported NIfTI role cohort or schema")


def _preflight_role_record(record, sampling, source_path=None):
    cohort_id = _role_cohort(record)
    spec = _cohort_spec(cohort_id)
    keys = {"version", "dataset", "synapse_entity", "synapse_version", "archive_md5", "archive_bytes",
            "archive_path", "receipt_path", "receipt_sha256", "member_path", "case_key", "member_sha256",
            "member_bytes", "manifest_path", "manifest_sha256", "sample_index", "role", "sequence", "paper"}
    if spec["v2"]:
        keys.add("cohort_id")
    if set(record) != keys:
        raise ValueError("complete archive-bound role record required")
    if (type(sampling) is not dict or set(sampling) != {"seed", "sample_index"}
            or type(sampling["seed"]) is not int or sampling["seed"] != spec["seed"]
            or type(sampling["sample_index"]) is not int
            or sampling["sample_index"] not in range(1, spec["count"] + 1)
            or type(record.get("sample_index")) is not int
            or record["sample_index"] != sampling["sample_index"]):
        raise ValueError("cohort seed or sample index does not bind")
    if (type(record["manifest_path"]) is not str or type(record["archive_path"]) is not str
            or type(record["receipt_path"]) is not str
            or type(record["manifest_sha256"]) is not str
            or type(record["receipt_sha256"]) is not str):
        raise ValueError("cohort metadata paths or digests are malformed")
    manifest, claim = _verify_header_manifest(record.get("manifest_path"), cohort_id)
    if record.get("manifest_sha256") != claim["sha256"]:
        raise ValueError("pinned header-manifest claim differs")
    pair = _manifest_pair(manifest, sampling["sample_index"])
    if (record.get("member_path") != pair["files"]["t1c"]["archive_entry"]
            or record.get("case_key") != pair["archive_parent"].split("/")[-1]):
        raise ValueError("cohort member is not fixed at this index in pinned header manifest")
    entry = pair["files"]["t1c"]
    if (record["dataset"] != DATASET_NAME or record["synapse_entity"] != SYNAPSE_ENTITY
            or record["synapse_version"] != SYNAPSE_VERSION
            or record["archive_md5"] != spec["archive_md5"]
            or record["archive_bytes"] != spec["archive_bytes"]
            or record["receipt_sha256"] != spec["receipt_sha256"]
            or record["member_sha256"] != entry["sha256"]
            or record["member_bytes"] != entry["bytes"]
            or record["role"] != "t1c" or record["sequence"] != T1CE
            or record["paper"] != DATASET_PAPER):
        raise ValueError("cohort role declaration differs from pinned header manifest")
    if source_path is not None:
        basename = Path(source_path).name
        if basename != _validate_member_path(record["member_path"]).name:
            raise ValueError("source basename does not bind cohort member")
    receipt_sha, _ = _verify_acquisition_receipt(
        record["archive_path"], record["receipt_path"], cohort_id)
    if receipt_sha != record["receipt_sha256"]:
        raise ValueError("pinned acquisition receipt claim differs")
    return cohort_id, spec, pair


def _validate_role_record(record, source_path, source_sha, source_bytes, sampling):
    keys = {"version", "dataset", "synapse_entity", "synapse_version", "archive_md5", "archive_bytes",
            "archive_path", "receipt_path", "receipt_sha256", "member_path", "case_key", "member_sha256",
            "member_bytes", "manifest_path", "manifest_sha256", "sample_index", "role", "sequence", "paper"}
    cohort_id, spec, pair = _preflight_role_record(record, sampling, source_path)
    if spec["v2"]:
        keys = keys | {"cohort_id"}
    if not isinstance(record, dict) or set(record) != keys:
        raise ValueError("complete archive-bound role record required")
    member = _validate_member_path(record["member_path"])
    basename = Path(source_path).name
    case_key = basename.removesuffix("_t1c.nii.gz").removesuffix("_t1c.nii")
    if (record["version"] != (COHORT_ROLE_VERSION if spec["v2"] else ROLE_RECORD_VERSION)
            or record["dataset"] != DATASET_NAME
            or record["synapse_entity"] != SYNAPSE_ENTITY or record["synapse_version"] != SYNAPSE_VERSION
            or record["archive_md5"] != spec["archive_md5"] or record["archive_bytes"] != spec["archive_bytes"]
            or type(record["archive_path"]) is not str or type(record["receipt_path"]) is not str
            or record["paper"] != DATASET_PAPER
            or record["role"] != "t1c" or record["sequence"] != T1CE
            or member.name != basename or not basename.lower().endswith(("_t1c.nii.gz", "_t1c.nii"))
            or record["case_key"] != case_key or record["member_sha256"] != source_sha
            or record["member_bytes"] != source_bytes or type(source_sha) is not str
            or not _SHA256.fullmatch(source_sha) or type(source_bytes) is not int
            or type(record["member_sha256"]) is not str or not _SHA256.fullmatch(record["member_sha256"])
            or type(record["member_bytes"]) is not int or type(record["receipt_sha256"]) is not str
            or not _SHA256.fullmatch(record["receipt_sha256"])
            or type(record["manifest_path"]) is not str or type(record["manifest_sha256"]) is not str
            or not _SHA256.fullmatch(record["manifest_sha256"])
            or type(record["sample_index"]) is not int or record["sample_index"] not in range(1, spec["count"] + 1)
            or sampling != {"seed": spec["seed"], "sample_index": record["sample_index"]}):
        raise ValueError("archive-bound role does not bind this BraTS T1c file")
    entry = pair["files"]["t1c"]
    if (entry["archive_entry"] != record["member_path"] or entry["sha256"] != source_sha
            or entry["bytes"] != source_bytes or Path(entry["local_relative_path"]).name != basename):
        raise ValueError("source member is not the selected image in the pinned header manifest")
    receipt_sha, _ = _verify_acquisition_receipt(record["archive_path"], record["receipt_path"], cohort_id)
    if receipt_sha != record["receipt_sha256"]:
        raise ValueError("pinned acquisition receipt claim differs")
    _verify_archive_member(record["archive_path"], record["member_path"], source_sha, source_bytes,
                           entry["zip_crc32"], cohort_id)
    return record


@dataclass(frozen=True)
class NiftiSourceIntent:
    """Immutable image-only contract; it has no reference-mask field."""
    canonical_json: bytes

    def __post_init__(self):
        if type(self.canonical_json) is not bytes or _json_bytes(json.loads(self.canonical_json)) != self.canonical_json:
            raise ValueError("canonical NIfTI intent bytes required")
        value = self.payload
        version = value.get("version")
        keys = {"version", "source", "geometry", "role_record", "sampling"}
        if version == COHORT_INTENT_VERSION:
            keys = keys | {"cohort_id"}
        if set(value) != keys or version not in (INTENT_VERSION, COHORT_INTENT_VERSION):
            raise ValueError("unsupported NIfTI source-intent schema")
        cohort_id = LEGACY_COHORT if version == INTENT_VERSION else value["cohort_id"]
        spec = _cohort_spec(cohort_id)
        if (version == COHORT_INTENT_VERSION) != spec["v2"]:
            raise ValueError("NIfTI cohort and intent version differ")
        source, geometry, claim, sampling = (value[k] for k in ("source", "geometry", "role_record", "sampling"))
        if (not isinstance(source, dict) or set(source) != {"path", "bytes", "sha256"}
                or type(source["path"]) is not str or type(source["bytes"]) is not int
                or not 0 < source["bytes"] <= MAX_FILE_BYTES or type(source["sha256"]) is not str
                or not _SHA256.fullmatch(source["sha256"])):
            raise ValueError("invalid bounded NIfTI source claim")
        if not isinstance(geometry, dict) or set(geometry) != {
                "shape_ijk", "dtype", "spatial_units", "time_units", "qform_code", "sform_code",
                "affine_ras", "axis_codes", "spacing_mm", "slope", "intercept"}:
            raise ValueError("invalid NIfTI geometry claim")
        if (not isinstance(claim, dict) or set(claim) != {"path", "bytes", "sha256"}
                or type(claim["path"]) is not str or type(claim["bytes"]) is not int
                or not 0 < claim["bytes"] <= MAX_METADATA_BYTES or type(claim["sha256"]) is not str
                or not _SHA256.fullmatch(claim["sha256"])):
            raise ValueError("source-manifest file claim required")
        if (not isinstance(sampling, dict) or set(sampling) != {"seed", "sample_index"}
                or type(sampling["seed"]) is not int or sampling["seed"] != spec["seed"]
                or type(sampling["sample_index"]) is not int
                or sampling["sample_index"] not in range(1, spec["count"] + 1)):
            raise ValueError("fixed cohort header-manifest sampling required")

    @property
    def payload(self):
        return json.loads(self.canonical_json)

    @property
    def sha256(self):
        return hashlib.sha256(self.canonical_json).hexdigest()

    @property
    def cohort_id(self):
        return self.payload.get("cohort_id", LEGACY_COHORT)


def require_sealed_intent(intent, *, real=False):
    """Declaration-only gate, safe to call before source/model or run-dir I/O."""
    if type(intent) is not NiftiSourceIntent:
        raise ValueError("NIfTI source intent required")
    spec = _cohort_spec(intent.cohort_id)
    if real and spec["synthetic"]:
        raise ValueError("synthetic cohort cannot enter the real CPU path")
    return spec


def capture_source_intent(image_path, *, role_record_path, sampling_seed, sample_index):
    """Capture header/hash only and verify the explicit source-manifest record."""
    role, role_claim = _read_record(role_record_path)
    _role_cohort(role)  # Unknown cohorts must precede even source lstat.
    if Path(image_path).is_symlink():
        raise ValueError("source symlink is unsupported")
    cohort_id, spec, pair = _preflight_role_record(
        role, {"seed": sampling_seed, "sample_index": sample_index}, image_path)
    path = _safe_file(image_path)
    before = _file_stamp(path)
    source_sha, source_bytes = _sha256_file(path)
    _validate_role_record(role, path, source_sha, source_bytes,
                          {"seed": sampling_seed, "sample_index": sample_index})
    geometry = _nifti_header(path)
    _verify_sealed_geometry(geometry, pair["files"]["t1c"], cohort_id)
    after_sha, after = _sha256_file(path), _file_stamp(path)
    if after_sha[0] != source_sha or after[2] != source_bytes or before != after:
        raise ValueError("NIfTI source changed during intent capture")
    payload = {"version": COHORT_INTENT_VERSION if spec["v2"] else INTENT_VERSION,
               "source": {"path": str(path), "bytes": source_bytes, "sha256": source_sha},
               "geometry": geometry, "role_record": role_claim,
               "sampling": {"seed": sampling_seed, "sample_index": sample_index}}
    if spec["v2"]:
        payload["cohort_id"] = cohort_id
    return NiftiSourceIntent(_json_bytes(payload))


def verify_source_intent(intent):
    """Freshly check source bytes/header and manifest binding; no voxels decoded."""
    if not isinstance(intent, NiftiSourceIntent):
        raise ValueError("NiftiSourceIntent required")
    require_sealed_intent(intent)
    value = intent.payload
    source, claim = value["source"], value["role_record"]
    role, observed_claim = _read_record(claim["path"])
    if observed_claim != claim:
        raise ValueError("source-manifest bytes changed")
    cohort_id, _, pair = _preflight_role_record(role, value["sampling"], source["path"])
    if cohort_id != intent.cohort_id:
        raise ValueError("source role and intent cohort differ")
    path = _safe_file(source["path"])
    before = _file_stamp(path)
    source_sha, source_bytes = _sha256_file(path)
    if before[2] != source["bytes"] or source_bytes != source["bytes"] or source_sha != source["sha256"]:
        raise ValueError("NIfTI source byte identity changed")
    _validate_role_record(role, path, source_sha, source_bytes, value["sampling"])
    geometry = _nifti_header(path)
    _verify_sealed_geometry(geometry, pair["files"]["t1c"], cohort_id)
    after_sha, after = _sha256_file(path), _file_stamp(path)
    if before != after or after_sha[0] != source["sha256"] or geometry != value["geometry"]:
        raise ValueError("NIfTI source changed or geometry differs from frozen intent")
    return geometry


def read_verified_image(intent):
    """Read a fresh verified image array; call inside a monitored worker before inference."""
    import nibabel as nib
    import numpy as np

    geometry = verify_source_intent(intent)
    path = Path(intent.payload["source"]["path"])
    before = _file_stamp(path)
    image = nib.load(str(path), mmap=False)
    array = np.asanyarray(image.dataobj)
    if (array.shape != tuple(geometry["shape_ijk"]) or not np.isfinite(array).all()
            or not np.count_nonzero(array) or float(np.max(array)) == float(np.min(array))):
        raise ValueError("NIfTI voxel data are nonfinite, empty, or degenerate")
    source_sha, source_bytes = _sha256_file(path)
    if before != _file_stamp(path) or source_sha != intent.payload["source"]["sha256"] or source_bytes != intent.payload["source"]["bytes"]:
        raise ValueError("NIfTI source changed during voxel read")
    verify_source_intent(intent)
    array = np.ascontiguousarray(array)
    array.flags.writeable = False
    return array, geometry


def snapshot_source(intent, snapshot_directory):
    """Copy verified bytes to a fresh private directory for downstream consumption."""
    source_geometry = verify_source_intent(intent)
    source = Path(intent.payload["source"]["path"])
    directory = Path(snapshot_directory)
    if (not directory.is_absolute() or directory.exists() or directory.is_symlink()
            or any(parent.is_symlink() for parent in directory.parents)):
        raise ValueError("fresh absolute snapshot directory required")
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    target = directory / source.name
    before = _file_stamp(source)
    digest = hashlib.sha256()
    try:
        with source.open("rb") as reader, target.open("xb") as writer:
            for block in iter(lambda: reader.read(1024**2), b""):
                if writer.tell() + len(block) > MAX_FILE_BYTES:
                    raise ValueError("source exceeds snapshot byte limit")
                digest.update(block)
                writer.write(block)
            writer.flush()
            os.fsync(writer.fileno())
        after = _file_stamp(source)
        copied_sha, copied_bytes = _sha256_file(target)
        if (before != after or digest.hexdigest() != intent.payload["source"]["sha256"]
                or copied_sha != digest.hexdigest() or copied_bytes != before[2]):
            raise ValueError("source changed while snapshotting")
        target.chmod(0o400)
        role_claim = intent.payload["role_record"]
        snapshot_intent = capture_source_intent(target, role_record_path=role_claim["path"],
            sampling_seed=intent.payload["sampling"]["seed"], sample_index=intent.payload["sampling"]["sample_index"])
        if snapshot_intent.cohort_id != intent.cohort_id:
            raise ValueError("snapshot cohort changed")
        if snapshot_intent.payload["geometry"] != source_geometry:
            raise ValueError("snapshot geometry changed")
        return snapshot_intent
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def _validate_pair_record(record, intent, mask_path, mask_sha, mask_bytes):
    keys = {"version", "dataset", "synapse_entity", "synapse_version", "archive_md5", "archive_path", "case_key",
            "image_member_path", "image_sha256", "reference_member_path", "reference_sha256", "reference_bytes",
            "manifest_path", "manifest_sha256", "sample_index", "reference_role"}
    spec = require_sealed_intent(intent)
    if spec["v2"]:
        keys = keys | {"cohort_id"}
    source = intent.payload["source"]
    role_claim = intent.payload["role_record"]
    role, observed_role_claim = _read_record(role_claim["path"])
    if observed_role_claim != role_claim:
        raise ValueError("source-manifest role record changed")
    if not isinstance(record, dict) or set(record) != keys:
        raise ValueError("complete image/reference pair record required")
    member = _validate_member_path(record["reference_member_path"])
    case_key = Path(mask_path).name.removesuffix("_gtv.nii.gz").removesuffix("_gtv.nii")
    if (record["version"] != (COHORT_PAIR_VERSION if spec["v2"] else PAIR_RECORD_VERSION)
            or (spec["v2"] and record["cohort_id"] != intent.cohort_id)
            or record["dataset"] != DATASET_NAME
            or record["synapse_entity"] != SYNAPSE_ENTITY or record["synapse_version"] != SYNAPSE_VERSION
            or record["archive_md5"] != spec["archive_md5"] or record["archive_path"] != role["archive_path"]
            or record["case_key"] != role["case_key"]
            or record["image_member_path"] != role["member_path"] or record["image_sha256"] != source["sha256"]
            or member.name != Path(mask_path).name or not member.name.lower().endswith(("_gtv.nii.gz", "_gtv.nii"))
            or case_key != role["case_key"] or record["reference_sha256"] != mask_sha
            or record["reference_bytes"] != mask_bytes or record["reference_role"] != "gtv"
            or member.parent != _validate_member_path(role["member_path"]).parent
            or record["manifest_path"] != role["manifest_path"]
            or record["manifest_sha256"] != role["manifest_sha256"]
            or type(record["sample_index"]) is not int or record["sample_index"] != role["sample_index"]):
        raise ValueError("image/reference pair record does not bind the same BraTS case")
    manifest, _ = _verify_header_manifest(role["manifest_path"], intent.cohort_id)
    pair = _manifest_pair(manifest, role["sample_index"])
    entry = pair["files"]["gtv"]
    if (entry["archive_entry"] != record["reference_member_path"] or entry["sha256"] != mask_sha
            or entry["bytes"] != mask_bytes or Path(entry["local_relative_path"]).name != Path(mask_path).name):
        raise ValueError("reference member is not the selected GTV in the pinned header manifest")
    _verify_archive_member(role["archive_path"], record["reference_member_path"], mask_sha, mask_bytes,
                           entry["zip_crc32"], intent.cohort_id)
    _verify_sealed_geometry(_nifti_header(mask_path), entry, intent.cohort_id)
    return record


@dataclass(frozen=True)
class EvaluationReference:
    """Evaluation-only GTV identity, kept separate from model input intent."""
    canonical_json: bytes

    def __post_init__(self):
        if type(self.canonical_json) is not bytes or _json_bytes(json.loads(self.canonical_json)) != self.canonical_json:
            raise ValueError("canonical reference bytes required")
        value = self.payload
        pair_claim = value.get("pair_record")
        if (set(value) != {"version", "scope", "image_intent_sha256", "source", "geometry", "positive_voxels", "pair_record"}
                or value["version"] != REFERENCE_VERSION or value["scope"] != "evaluation-only"
                or type(value["image_intent_sha256"]) is not str or not _SHA256.fullmatch(value["image_intent_sha256"])
                or type(value["positive_voxels"]) is not int or value["positive_voxels"] < 1
                or not isinstance(value["source"], dict) or set(value["source"]) != {"path", "bytes", "sha256"}
                or type(value["source"]["path"]) is not str or type(value["source"]["bytes"]) is not int
                or not 0 < value["source"]["bytes"] <= MAX_FILE_BYTES
                or type(value["source"]["sha256"]) is not str or not _SHA256.fullmatch(value["source"]["sha256"])
                or not isinstance(value["geometry"], dict)
                or set(value["geometry"]) != {"shape_ijk", "dtype", "spatial_units", "time_units", "qform_code",
                    "sform_code", "affine_ras", "axis_codes", "spacing_mm", "slope", "intercept"}
                or not isinstance(pair_claim, dict) or set(pair_claim) != {"path", "bytes", "sha256"}
                or type(pair_claim["path"]) is not str or type(pair_claim["bytes"]) is not int
                or not 0 < pair_claim["bytes"] <= MAX_METADATA_BYTES
                or type(pair_claim["sha256"]) is not str or not _SHA256.fullmatch(pair_claim["sha256"])):
            raise ValueError("invalid evaluation-reference contract")

    @property
    def payload(self):
        return json.loads(self.canonical_json)


def _read_reference(reference, intent):
    import nibabel as nib
    import numpy as np

    if not isinstance(reference, EvaluationReference) or reference.payload["image_intent_sha256"] != intent.sha256:
        raise ValueError("evaluation reference is not bound to this source intent")
    verify_source_intent(intent)
    value = reference.payload
    path = _safe_file(value["source"]["path"])
    image_path = _safe_file(intent.payload["source"]["path"])
    if os.path.samefile(path, image_path):
        raise ValueError("reference must not be the source image or a hard link to it")
    before, (mask_sha, mask_bytes) = _file_stamp(path), _sha256_file(path)
    if mask_sha != value["source"]["sha256"] or mask_bytes != value["source"]["bytes"]:
        raise ValueError("evaluation-reference source bytes differ from the frozen identity")
    pair, pair_claim = _read_record(value["pair_record"]["path"])
    if pair_claim != value["pair_record"]:
        raise ValueError("image/reference pair record changed")
    _validate_pair_record(pair, intent, path, mask_sha, mask_bytes)
    geometry = _nifti_header(path)
    if geometry != value["geometry"]:
        raise ValueError("evaluation-reference geometry claim changed")
    source_geometry = intent.payload["geometry"]
    if (geometry["shape_ijk"] != source_geometry["shape_ijk"]
            or _corner_world_error(geometry["affine_ras"], source_geometry["affine_ras"], geometry["shape_ijk"]) > WORLD_ATOL_MM):
        raise ValueError("reference mask must already match source grid in world coordinates")
    mask_image = nib.load(str(path), mmap=False)
    mask = np.asanyarray(mask_image.dataobj)
    if mask.shape != tuple(geometry["shape_ijk"]) or not np.isfinite(mask).all() or not np.isin(mask, (0, 1)).all():
        raise ValueError("evaluation reference must be a finite binary 0/1 mask")
    positive = int(np.count_nonzero(mask))
    after_sha, after = _sha256_file(path), _file_stamp(path)
    if (positive == 0 or positive != value["positive_voxels"] or before != after
            or after_sha[0] != mask_sha or mask_bytes != value["source"]["bytes"]):
        raise ValueError("empty or changed evaluation reference")
    verify_source_intent(intent)
    mask = np.ascontiguousarray(mask)
    mask.flags.writeable = False
    return mask


def bind_evaluation_reference(intent, mask_path, *, pair_record_path):
    """Bind a same-case binary GTV for evaluation, never as model input."""
    import nibabel as nib
    import numpy as np

    image_geometry = verify_source_intent(intent)
    image_path = _safe_file(intent.payload["source"]["path"])
    path = _safe_file(mask_path)
    if os.path.samefile(path, image_path):
        raise ValueError("reference must be separate from source image")
    before = _file_stamp(path)
    mask_sha, mask_bytes = _sha256_file(path)
    pair, pair_claim = _read_record(pair_record_path)
    _validate_pair_record(pair, intent, path, mask_sha, mask_bytes)
    geometry = _nifti_header(path)
    if (geometry["shape_ijk"] != image_geometry["shape_ijk"]
            or _corner_world_error(geometry["affine_ras"], image_geometry["affine_ras"], geometry["shape_ijk"]) > WORLD_ATOL_MM):
        raise ValueError("reference mask must already match source grid in world coordinates")
    mask_image = nib.load(str(path), mmap=False)
    mask = np.asanyarray(mask_image.dataobj)
    if mask.shape != tuple(image_geometry["shape_ijk"]) or not np.isfinite(mask).all() or not np.isin(mask, (0, 1)).all():
        raise ValueError("evaluation reference must be a finite binary 0/1 mask")
    positive = int(np.count_nonzero(mask))
    after_sha, after = _sha256_file(path), _file_stamp(path)
    if positive == 0 or before != after or after_sha[0] != mask_sha or mask_bytes != after[2]:
        raise ValueError("empty or changed evaluation reference")
    verify_source_intent(intent)
    payload = {"version": REFERENCE_VERSION, "scope": "evaluation-only", "image_intent_sha256": intent.sha256,
               "source": {"path": str(path), "bytes": mask_bytes, "sha256": mask_sha},
               "geometry": geometry, "positive_voxels": positive, "pair_record": pair_claim}
    reference = EvaluationReference(_json_bytes(payload))
    _read_reference(reference, intent)
    return reference


def read_verified_reference(reference, intent):
    """Freshly revalidate pair, bytes, binary labels, and grid at metric-consumption time."""
    return _read_reference(reference, intent)
