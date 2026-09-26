"""Source-intent Raidionics execution preparation with explicit fake/real modes.

prepare_package is an UNSUPERVISED helper for an already supplied SeriesVolume.
The supervised path consumes its independently frozen metadata and bounds all
large input, source parsing, compute, reload and validation work in children.
Real capability requires a complete explicit source intent and mode; this is not
authorization. Initial prepare_package remains an unsupervised compatibility helper.
"""
from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import importlib
import json
import math
import os
import platform
import re
import resource
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).absolute().parents[1]))
from experiments import raidionics_cpu_patch_probe as control

VERSION = "raidionics-general-case-fake-v1"  # Preserved artifact schema; execution/intent fields now select the explicit mode.
SOURCE_SHA = "18670d7909898b78879e31cd75c963bf5dd879e3"
SOURCE_ROOT = control.ARTIFACT_ROOT / ("backend-source-" + SOURCE_SHA)
MAX_VOXELS = 64 * 1024**2
MAX_IMAGE_BYTES = 1024**3
MAX_JSON_BYTES = 1024**2
THREAD_ENV = {name: "1" for name in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS", "BLIS_NUM_THREADS")}
ASSET = {"asset_id": 95775129, "zip_sha256": control.ZIP_SHA256, "zip_bytes": control.ZIP_SIZE,
         "onnx_sha256": control.MODEL_SHA256, "onnx_bytes": control.MODEL_SIZE,
         "preprocessing_sha256": "ccb73442ba1ae3ed6c9eebd0d7cb892bb1514558aa09780147c1847228096b11",
         "pipeline_sha256": "e71f252171fe7ab31077c110920a8b7a5438c3e9c96163ed157f1b8c398ea9a5",
         "output_config_sha256": "ae3e2fd19a219702b017795c640cbe48c17e29df852ac0ae1aa202752700aac5"}
CONFIG = {"volume_category": "unique>25 or max>255 or min<-1", "crop": "minimum", "spacing_mm": [1, 1, 1], "interpolation_order": 1, "percentile": [0, 99.995],
          "MRI_negative": "zero", "normalization": "default_minmax", "patch": [160, 160, 160], "offset": [0, 0, 0],
          "predictions_use_preprocessed_data": False, "batch": 1, "channels": "last", "swap": False, "TTA": 0, "fusion": "maximum",
          "reconstruction_method": "thresholding", "reconstruction_order": "resample_first",
          "thresholds": [.5, .5], "foreground_channel": 1, "activation": "softmax", "provider": "CPUExecutionProvider"}
SUCCESS = "accepted_general_fake_case_only"


def json_bytes(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError("metadata exceeds bounded JSON contract")
    return raw


def digest(value):
    return hashlib.sha256(json_bytes(value)).hexdigest()


def file_hash(path, limit=MAX_IMAGE_BYTES):
    path = Path(path)
    if path.is_symlink() or any(p.is_symlink() for p in path.parents) or not path.is_file() or path.stat().st_size > limit:
        raise ValueError("missing, oversized or symlink artifact")
    result = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024**2):
            result.update(block)
    return result.hexdigest()


def read_json(path):
    file_hash(path, MAX_JSON_BYTES)
    value = json.loads(Path(path).read_text())
    if not isinstance(value, dict):
        raise ValueError("JSON object required")
    return value


def write_json(path, value):
    with Path(path).open("xb") as stream:
        stream.write(json_bytes(value))


def code_hashes():
    root = Path(__file__).absolute().parents[1]
    return {name: file_hash(root / name, MAX_JSON_BYTES) for name in (
        "experiments/raidionics_case_runner.py", "experiments/raidionics_cpu_patch_probe.py",
        "experiments/raidionics_pipeline_probe.py", "experiments/raidionics_geometry_probe.py",
        "experiments/raidionics_dicom_io_probe.py", "study_data.py", "dicom_geometry.py", "tumor_model_admission.py")}


def shape_guard(shape, axis_limit=1024):
    if (not isinstance(shape, (list, tuple)) or len(shape) != 3 or any(type(n) is not int or n < 2 or n > axis_limit for n in shape)
            or math.prod(shape) > MAX_VOXELS):
        raise ValueError("volume dimensions exceed prepared bounds or are degenerate")


@dataclass(frozen=True)
class FrozenRequest:
    canonical_json: bytes

    def __post_init__(self):
        if type(self.canonical_json) is not bytes or len(self.canonical_json) > MAX_JSON_BYTES:
            raise ValueError("bounded immutable request bytes required")
        if json_bytes(json.loads(self.canonical_json)) != self.canonical_json:
            raise ValueError("request must be canonical")

    @property
    def payload(self):
        return json.loads(self.canonical_json)

    @property
    def sha256(self):
        return hashlib.sha256(self.canonical_json).hexdigest()


INTENT_VERSION = "raidionics-source-intent-v1"
REAL_EXECUTION = "explicit-source-intent-real-cpu"


def safe_path(path):
    path = Path(path)
    if not path.is_absolute() or path.is_symlink() or any(p.is_symlink() for p in path.parents):
        raise ValueError("absolute nonsymlink path required")
    return path


@dataclass(frozen=True)
class SourceIntent(FrozenRequest):
    """Bounded explicit local intent, not patient access or inference authorization.

    Construction checks metadata only. Directory/record/DICOM contents are read
    exclusively by the monitored prepare/verify stages after GO.
    """
    def __post_init__(self):
        super().__post_init__()
        value = self.payload
        if (set(value) != {"version", "root", "files", "study_uid", "series_uid", "role_record", "mode"}
                or value["version"] != INTENT_VERSION or value["mode"] not in ("fake", "real")
                or type(value["root"]) is not str or not Path(value["root"]).is_absolute()
                or any(type(value[k]) is not str or not value[k] for k in ("study_uid", "series_uid"))):
            raise ValueError("complete explicit source intent required")
        files = value["files"]
        if not isinstance(files, list) or not 2 <= len(files) <= 1024:
            raise ValueError("bounded full inventory required")
        for item in files:
            if (not isinstance(item, dict) or set(item) != {"path", "bytes", "sha256", "sop"}
                    or type(item["path"]) is not str or Path(item["path"]).is_absolute()
                    or not Path(item["path"]).parts or any(part in (".", "..") for part in item["path"].split("/"))
                    or type(item["sop"]) is not str or not item["sop"]):
                raise ValueError("relative inventory path/SOP required")
            check_file_claim(item, MAX_IMAGE_BYTES)
        if (len({i["path"] for i in files}) != len(files) or len({i["sop"] for i in files}) != len(files)
                or sum(i["bytes"] for i in files) > MAX_IMAGE_BYTES):
            raise ValueError("duplicate or oversized inventory")
        record = value["role_record"]
        if not isinstance(record, dict) or set(record) != {"path", "bytes", "sha256"} or not Path(record["path"]).is_absolute():
            raise ValueError("external role record claim required")
        check_file_claim(record, MAX_JSON_BYTES)
        if Path(record["path"]).is_relative_to(Path(value["root"])):
            raise ValueError("role record must be external to image inventory")


def check_file_claim(claim, cap):
    if (type(claim.get("bytes")) is not int or not 0 < claim["bytes"] <= cap
            or type(claim.get("sha256")) is not str or re.fullmatch("[0-9a-f]{64}", claim["sha256"]) is None):
        raise ValueError("bounded byte size and SHA256 claim required")


def read_claim(path, claim, decode):
    """Hash→seek→decode same handle, then hash/fstat/path-change rejection."""
    path = safe_path(path)
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if before.st_size != claim["bytes"] or not path.is_file():
            raise ValueError("source file size mismatch")
        def measured_hash():
            result = hashlib.sha256()
            while block := stream.read(1024**2):
                result.update(block)
            return result.hexdigest()
        if measured_hash() != claim["sha256"]:
            raise ValueError("source bytes hash mismatch")
        stream.seek(0)
        result = decode(stream)
        stream.seek(0)
        after_hash = measured_hash()
        after = os.fstat(stream.fileno())
        current = safe_path(path).stat()
        stamp = lambda stat: (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        if after_hash != claim["sha256"] or stamp(before) != stamp(after) or stamp(current) != stamp(after):
            raise ValueError("source changed during same-handle read")
        return result


def read_intent_source(intent):
    """Heavy, strict, sequential source read; call only inside monitored stages."""
    import pydicom

    from study_data import SeriesVolume, is_supported_classic_image
    from tumor_model_admission import MRISequenceEvidence, SequenceEvidenceState
    value = intent.payload
    root = safe_path(value["root"])
    actual = set()
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            safe_path(Path(directory) / name)
        actual.update(str((Path(directory) / name).relative_to(root)) for name in files)
    if not root.is_dir() or actual != {i["path"] for i in value["files"]}:
        raise ValueError("full source inventory extra/missing files")
    role = read_claim(value["role_record"]["path"], value["role_record"], lambda stream: json.load(stream))
    expected_role = {"state": "confirmed", "sequence": "contrast-enhanced-t1-weighted",
                     "study_uid": value["study_uid"], "series_uid": value["series_uid"],
                     "sops": sorted(i["sop"] for i in value["files"]), "inventory_digest": digest(value["files"])}
    if (not isinstance(role, dict) or set(role) != set(expected_role) | {"basis"}
            or role.get("basis") not in ("human-reviewed-record", "source-manifest")
            or any(not control.contract_matches(role.get(k), v) for k, v in expected_role.items())):
        raise ValueError("external T1-CE role record/source inventory mismatch")
    datasets = []
    matrix = None
    intensity_branch = None
    for item in value["files"]:
        def decode(stream, item=item):
            nonlocal matrix, intensity_branch
            header = pydicom.dcmread(stream, stop_before_pixels=True)
            if (not is_supported_classic_image(header) or str(header.Modality) != "MR"
                    or str(header.StudyInstanceUID) != value["study_uid"] or str(header.SeriesInstanceUID) != value["series_uid"]
                    or str(header.SOPInstanceUID) != item["sop"]):
                raise ValueError("complete ClassicMR Study/Series/SOP identity mismatch")
            dimensions = (int(header.Rows), int(header.Columns))
            shape_guard([len(value["files"]), *dimensions])
            if matrix is not None and dimensions != matrix:
                raise ValueError("mixed source matrices")
            matrix = dimensions
            if (int(header.get("SamplesPerPixel", 0)) != 1 or header.get("PhotometricInterpretation") != "MONOCHROME2"
                    or int(header.get("BitsAllocated", 0)) not in (8, 16, 32)
                    or int(header.get("PixelRepresentation", -1)) not in (0, 1)):
                raise ValueError("unsupported bounded stored MR pixel representation")
            branch, _ = mr_transform(header)
            if intensity_branch is not None and branch != intensity_branch:
                raise ValueError("mixed MR intensity branches rejected")
            intensity_branch = branch
            stream.seek(0)
            dataset = pydicom.dcmread(stream)
            pixels = dataset.pixel_array  # Decode failure rejects the entire intent.
            if pixels.shape != dimensions or pixels.dtype.kind not in "iu" or pixels.dtype.itemsize > 4:
                raise ValueError("decoded source shape/dtype mismatch")
            return dataset
        datasets.append(read_claim(root / item["path"], item, decode))
    # This is the explicitly bounded research path. Product callers retain the
    # default strict grid gate and never inherit this approximation.
    source = SeriesVolume.from_datasets(datasets, allow_bounded_mr_grid=True)
    rebuilt, key, _ = source_key(source, allow_bounded_mr_grid=True)
    if len(rebuilt.datasets) != len(value["files"]) or set(str(ds.SOPInstanceUID) for ds in rebuilt.datasets) != {i["sop"] for i in value["files"]}:
        raise ValueError("full source SOP set changed")
    evidence = MRISequenceEvidence(SequenceEvidenceState.CONFIRMED, role["sequence"], role["basis"],
                                   value["role_record"]["sha256"], key)
    return rebuilt, evidence


def prepare_intent(intent, directory):
    source, evidence = read_intent_source(intent)
    preprocessing_bounds(source)
    return prepare_package(source, evidence, directory, intent=intent)


def verify_intent_source(intent, frozen):
    source, evidence = read_intent_source(intent)
    preprocessing_bounds(source)
    expected = frozen.payload
    if (expected.get("source_intent_digest") != intent.sha256 or expected.get("source_intent") != intent.payload
            or source.source_binding != expected["source_binding"] or source.geometry_binding != expected["geometry_binding"]
            or not control.contract_matches(expected["role"], {"state": evidence.state.value, "sequence": evidence.sequence,
                "basis": evidence.basis, "record_digest": evidence.record_digest, "source_binding": asdict(evidence.source_binding)})):
        raise ValueError("independent fresh source/role differs from prepared request")


def preprocessing_bounds(source):
    """Qualify actual crop/resample/clip/normalization before assets or session."""
    import nibabel as nib

    from experiments import raidionics_pipeline_probe as pipeline
    functions, _ = load_functions()
    bridge = pipeline.prepare_bridge(source.volume, source.affine, source.source_binding["digest"])
    preprocess_image(nib.Nifti1Image(bridge["array_xyz"].copy(), bridge["affine_ras"]), functions)


def runtime_contract(*, testing=False):
    import numpy as np
    return {"onnxruntime": control.ORT_VERSION, "numpy": np.__version__, "python": sys.executable,
            "platform": sys.platform, "machine": platform.machine(), "providers": ["CPUExecutionProvider"],
            "options": {"intra_op_num_threads": 1, "inter_op_num_threads": 1, "execution_mode": "ORT_SEQUENTIAL", "fallback_disabled": True},
            "zip_sha256": ASSET["zip_sha256"], "onnx_sha256": ASSET["onnx_sha256"], "test_injected_ort": testing}


_REAL_FACTORY_QUALIFIED = object()
_ACTIVE_COMPUTE_REQUEST = None


@dataclass(frozen=True)
class RealSessionHandle:
    """Factory-qualified wrapper prevents ordinary accidental API misuse, not forgery."""
    session: object
    runtime: dict
    _qualification: object = None


def create_real_session(frozen, package, directory, *, ort_module=None):
    """Explicit real capability, not authorization; test injection is never CLI/job supplied.

    Must be invoked under compute GO. Reload/qualify source BEFORE fixed asset
    staging or lazy ORT import. No alternate paths, providers, version or factory.
    """
    if ort_module is None and _ACTIVE_COMPUTE_REQUEST != frozen.sha256:
        raise ValueError("real factory requires matching monitored compute GO")
    request, _, _ = load_package(frozen, package)
    if request.get("execution") != REAL_EXECUTION or request.get("source_intent", {}).get("mode") != "real":
        raise ValueError("complete explicit real source intent required before factory")
    intent = SourceIntent(json_bytes(request["source_intent"]))
    verify_intent_source(intent, frozen)
    directory = safe_path(Path(directory).absolute())
    directory.mkdir(exist_ok=False)
    zip_path = safe_path(control.FIXED_ZIP)
    model = control.stage_model(zip_path, directory)
    safe_path(model)
    ort = importlib.import_module("onnxruntime") if ort_module is None else ort_module
    if ort.__version__ != control.ORT_VERSION or "CPUExecutionProvider" not in ort.get_available_providers():
        raise ValueError("fixed ORT version/CPU-only runtime required")
    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    session = ort.InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"])
    session.disable_fallback()
    if ort_module is None and (not isinstance(ort.InferenceSession, type) or not isinstance(session, ort.InferenceSession)):
        raise ValueError("actual ORT session type required")
    actual_options = session.get_session_options()
    if (type(actual_options.intra_op_num_threads) is not int or actual_options.intra_op_num_threads != 1
            or type(actual_options.inter_op_num_threads) is not int or actual_options.inter_op_num_threads != 1
            or actual_options.execution_mode != ort.ExecutionMode.ORT_SEQUENTIAL):
        raise ValueError("actual ORT session options mismatch")
    handle = RealSessionHandle(session, runtime_contract(testing=ort_module is not None), _REAL_FACTORY_QUALIFIED)
    SessionFacade(handle)  # Metadata/provider validation before any forward.
    return handle


def mr_transform(dataset):
    """ClassicMR stored values: absence is retained, never synthesized as identity."""
    if hasattr(dataset, "ModalityLUTSequence") or hasattr(dataset, "RealWorldValueMappingSequence"):
        raise ValueError("unsupported MR intensity transform")
    present = [hasattr(dataset, name) for name in ("RescaleSlope", "RescaleIntercept")]
    if present == [False, False]:
        return "stored_values_no_encoded_transform", None
    if present != [True, True]:
        raise ValueError("partial MR rescale tags rejected")
    try:
        pair = [float(dataset.RescaleSlope), float(dataset.RescaleIntercept)]
    except (TypeError, ValueError) as error:
        raise ValueError("empty/invalid MR rescale tags rejected") from error
    if not all(math.isfinite(v) for v in pair) or pair != [1., 0.]:
        raise ValueError("nonfinite/nonidentity MR rescale rejected")
    return "explicit_identity", pair


def source_key(series, *, allow_bounded_mr_grid=False):
    """Unsupervised source rebuild, without routing through another model's gates."""
    import numpy as np

    from study_data import SeriesVolume
    from tumor_model_admission import SourceBinding
    if not isinstance(series, SeriesVolume):
        raise ValueError("SeriesVolume required")
    rebuilt = SeriesVolume.from_datasets(
        series.datasets, allow_bounded_mr_grid=allow_bounded_mr_grid)
    if (rebuilt.modality != "MR" or rebuilt.affine is None or rebuilt.source_binding is None
            or rebuilt.geometry_binding is None or rebuilt.intensity_unit != "stored"
            or not np.array_equal(rebuilt.volume, series.volume) or not np.array_equal(rebuilt.affine, series.affine)
            or rebuilt.source_binding != series.source_binding or rebuilt.geometry_binding != series.geometry_binding):
        raise ValueError("source rebuild/identity/geometry rejected")
    shape_guard(list(rebuilt.volume.shape))
    from experiments import raidionics_pipeline_probe as pipeline
    pipeline.validate_affine(rebuilt.affine)
    pairs = []
    branches = set()
    for ds in rebuilt.datasets:
        branch, pair = mr_transform(ds)
        branches.add(branch)
        pairs.append({"sop": str(ds.SOPInstanceUID), "rescale": pair})
    if len(branches) != 1:
        raise ValueError("mixed MR intensity branches rejected")
    volume_guard(rebuilt.volume)
    clipped = np.maximum(rebuilt.volume, 0)
    clipped = np.minimum(clipped, np.percentile(clipped, 99.995))
    if np.ptp(clipped) <= 0:
        raise ValueError("degenerate source or post-clipping intensity")
    key = SourceBinding(rebuilt.study_uid, rebuilt.series_uid, rebuilt.source_binding["digest"],
                        digest(rebuilt.geometry_binding), digest([str(ds.SOPInstanceUID) for ds in rebuilt.datasets]))
    return rebuilt, key, pairs


def prepare_package(series, evidence, directory, *, intent=None):
    """UNSUPERVISED freeze helper; callers must authorize any source they supply."""
    import numpy as np

    from tumor_model_admission import qualify_contrast_enhanced_t1
    source, key, pairs = source_key(series, allow_bounded_mr_grid=intent is not None)
    qualification = qualify_contrast_enhanced_t1(evidence, key)
    if not qualification.qualified:
        raise ValueError("T1-CE evidence rejected: " + ",".join(qualification.failed_gates))
    directory = Path(directory).absolute()
    if directory.is_symlink() or any(p.is_symlink() for p in directory.parents):
        raise ValueError("package cannot traverse symlinks")
    directory.mkdir(exist_ok=False)
    array = np.array(source.volume, dtype=np.float32, copy=True, order="C")
    with (directory / "source.npy").open("xb") as stream:
        np.save(stream, array, allow_pickle=False)
    request = {"version": VERSION, "execution": "fake-only-real-disabled", "asset_expectation": ASSET, "config": CONFIG,
               "code_sha256": code_hashes(), "source_commit": SOURCE_SHA,
               "shape_zyx": list(array.shape), "dtype": "float32", "affine_lps": source.affine.tolist(),
               "source_binding": source.source_binding, "geometry_binding": source.geometry_binding,
               "binding": asdict(key), "rescale": pairs, "rescale_digest": digest(pairs),
               "intensity_contract": "explicit_identity" if pairs[0]["rescale"] is not None else "stored_values_no_encoded_transform",
               "role": {"state": evidence.state.value, "sequence": evidence.sequence, "basis": evidence.basis,
                        "record_digest": evidence.record_digest, "source_binding": asdict(key)},
               "array_sha256": hashlib.sha256(array.tobytes()).hexdigest(), "source_file_sha256": file_hash(directory / "source.npy")}
    if intent is not None:
        request.update(source_intent=intent.payload, source_intent_digest=intent.sha256,
                       execution=REAL_EXECUTION if intent.payload["mode"] == "real" else "fake-only-real-disabled")
    frozen = FrozenRequest(json_bytes(request))
    write_json(directory / "request.json", request)
    return frozen


def _validate_request_geometry(request, source):
    import numpy as np

    from dicom_geometry import BOUNDED_MR_GRID_SCHEMA, POSITION_ATOL_MM

    geometry = request.get("geometry_binding")
    if not isinstance(geometry, dict):
        raise ValueError("frozen patient-space geometry binding is missing")
    schema = geometry.get("schema")
    if schema == "dicom-space-v1":
        if set(geometry) != {"schema", "affine_lps", "fingerprint"}:
            raise ValueError("legacy geometry binding contains unexpected approximation evidence")
        fingerprint = geometry.get("fingerprint")
        if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
            raise ValueError("legacy geometry fingerprint is invalid")
        affine = np.asarray(geometry.get("affine_lps"), dtype=float)
        if (affine.shape != (4, 4) or not np.isfinite(affine).all()
                or not np.allclose(affine[3], [0, 0, 0, 1], rtol=0.0, atol=1e-12)
                or abs(float(np.linalg.det(affine[:3, :3]))) < 1e-12):
            raise ValueError("legacy patient-space affine is invalid")
        return
    if schema != "dicom-space-bounded-mr-v1":
        raise ValueError("unsupported patient-space geometry schema")

    proof = geometry.get("fit_proof")
    proof_keys = {"algorithm", "budget_mm", "slice_count", "rows", "columns", "fixed_normal_lps",
                  "fitted_origin_lps", "slice_spacing_mm", "max_origin_error_mm", "max_corner_error_mm",
                  "max_full_grid_error_mm", "worst_sop_instance_uid", "source_geometry_fingerprint"}
    shape = request.get("shape_zyx")
    if ("source_intent" not in request or source.get("modality") != "MR"
            or not isinstance(proof, dict) or set(proof) != proof_keys
            or proof.get("algorithm") != BOUNDED_MR_GRID_SCHEMA
            or proof.get("budget_mm") != POSITION_ATOL_MM
            or proof.get("slice_count") != shape[0]
            or proof.get("rows") != shape[1] or proof.get("columns") != shape[2]
            or proof.get("source_geometry_fingerprint") != geometry.get("fingerprint")
            or proof.get("worst_sop_instance_uid") not in {frame["sop"] for frame in source["frames"]}):
        raise ValueError("bounded MR geometry proof/source contract mismatch")
    errors = []
    for name in ("max_origin_error_mm", "max_corner_error_mm", "max_full_grid_error_mm"):
        value = proof.get(name)
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or value > POSITION_ATOL_MM:
            raise ValueError("bounded MR geometry proof exceeds the 0.001 mm budget")
        errors.append(float(value))
    if not math.isclose(errors[2], max(errors[:2]), rel_tol=0.0, abs_tol=1e-12):
        raise ValueError("bounded MR geometry proof error summary is inconsistent")
    try:
        normal = np.asarray(proof.get("fixed_normal_lps"), dtype=float)
        origin = np.asarray(proof.get("fitted_origin_lps"), dtype=float)
        spacing = proof.get("slice_spacing_mm")
        affine = np.asarray(geometry.get("affine_lps"), dtype=float)
    except (TypeError, ValueError) as error:
        raise ValueError("bounded MR geometry affine/proof is malformed") from error
    if (normal.shape != (3,) or origin.shape != (3,) or not np.isfinite(normal).all()
            or not np.isfinite(origin).all()
            or not math.isclose(float(np.linalg.norm(normal)), 1.0, rel_tol=0.0, abs_tol=1e-10)
            or type(spacing) not in (int, float) or not math.isfinite(spacing) or spacing <= 0
            or affine.shape != (4, 4) or not np.isfinite(affine).all()
            or not np.allclose(affine[3], [0, 0, 0, 1], rtol=0.0, atol=1e-12)
            or not np.allclose(affine[:3, 2], normal * spacing, rtol=0.0, atol=1e-12)
            or not np.allclose(affine[:3, 3], origin, rtol=0.0, atol=1e-12)
            or abs(float(np.linalg.det(affine[:3, :3]))) < 1e-12):
        raise ValueError("bounded MR geometry affine/proof mismatch")


def validate_request(request):
    from tumor_model_admission import (
        MRISequenceEvidence,
        SequenceEvidenceState,
        SourceBinding,
        qualify_contrast_enhanced_t1,
    )
    execution = request.get("execution")
    if execution not in ("fake-only-real-disabled", REAL_EXECUTION):
        raise ValueError("unsupported request execution mode")
    if "source_intent" in request:
        intent = SourceIntent(json_bytes(request["source_intent"]))
        if (request.get("source_intent_digest") != intent.sha256 or request["role"]["record_digest"] != intent.payload["role_record"]["sha256"]
                or (execution == REAL_EXECUTION) != (intent.payload["mode"] == "real")):
            raise ValueError("source-intent/role/execution binding mismatch")
    elif execution == REAL_EXECUTION:
        raise ValueError("explicit source intent required for real mode")
    for key, value in (("version", VERSION), ("asset_expectation", ASSET),
                       ("config", CONFIG), ("code_sha256", code_hashes()), ("source_commit", SOURCE_SHA), ("dtype", "float32")):
        if not control.contract_matches(request.get(key), value):
            raise ValueError("current frozen request contract mismatch: " + key)
    shape_guard(request.get("shape_zyx"))
    key = SourceBinding(**request["binding"])
    role = request["role"]
    evidence = MRISequenceEvidence(SequenceEvidenceState(role["state"]), role["sequence"], role["basis"],
                                   role["record_digest"], SourceBinding(**role["source_binding"]))
    if not qualify_contrast_enhanced_t1(evidence, key).qualified:
        raise ValueError("frozen T1-CE evidence mismatch")
    source = request["source_binding"]
    if (source.get("schema") != "dicom-source-v1" or source.get("modality") != "MR"
            or source.get("unit") != "stored" or source.get("array_order") != "zyx"
            or len({frame["sop"] for frame in source["frames"]}) != len(source["frames"])
            or any(frame["rescale"] is not None for frame in source["frames"])):
        raise ValueError("classic stored MR binding contract mismatch")
    payload = {k: v for k, v in source.items() if k != "digest"}
    if digest(payload) != source.get("digest") or source["digest"] != key.source_digest:
        raise ValueError("frozen source binding digest mismatch")
    _validate_request_geometry(request, source)
    if (source["study_uid"] != key.study_instance_uid or source["series_uid"] != key.series_instance_uid
            or source["shape"] != request["shape_zyx"] or len(source["frames"]) != request["shape_zyx"][0]
            or digest(request["geometry_binding"]) != key.geometry_digest
            or request["geometry_binding"]["affine_lps"] != request["affine_lps"]
            or digest([frame["sop"] for frame in source["frames"]]) != key.ordered_sop_digest):
        raise ValueError("source/geometry/ordered SOP contract mismatch")
    if (digest(request["rescale"]) != request["rescale_digest"]
            or [r["sop"] for r in request["rescale"]] != [f["sop"] for f in source["frames"]]
            or request.get("intensity_contract") not in ("explicit_identity", "stored_values_no_encoded_transform")
            or any(not control.contract_matches(r["rescale"], [1., 0.] if request["intensity_contract"] == "explicit_identity" else None) for r in request["rescale"])):
        raise ValueError("frozen MR stored-value intensity branch mismatch")


def load_package(frozen, package):
    import numpy as np

    from experiments import raidionics_pipeline_probe as pipeline
    request = frozen.payload
    validate_request(request)
    package = Path(package)
    if json_bytes(read_json(package / "request.json")) != frozen.canonical_json:
        raise ValueError("stale or tampered request file")
    if file_hash(package / "source.npy") != request["source_file_sha256"]:
        raise ValueError("source file hash mismatch")
    array = np.load(package / "source.npy", mmap_mode="r", allow_pickle=False)
    if array.shape != tuple(request["shape_zyx"]) or array.dtype != np.float32 or not np.isfinite(array).all():
        raise ValueError("source storage shape/dtype/finite mismatch")
    if hashlib.sha256(array.tobytes()).hexdigest() != request["array_sha256"]:
        raise ValueError("source array hash mismatch")
    volume_guard(array)
    for index, frame in enumerate(request["source_binding"]["frames"]):
        dtype = np.dtype(frame["dtype"])
        if dtype.kind not in "iu" or dtype.itemsize > 4:
            raise ValueError("unsupported stored MR sample dtype")
        raw = np.asarray(array[index], dtype=dtype)
        if not np.array_equal(raw, array[index]) or hashlib.sha256(raw.tobytes()).hexdigest() != frame["pixels"]:
            raise ValueError("source ordered pixel binding mismatch")
    affine = pipeline.validate_affine(request["affine_lps"])
    return request, array, affine


def volume_guard(array):
    """Exact pinned input_file_category_disambiguation predicate; no override.

    The source function's SimpleITK disk loader is omitted; this applies its
    literal predicate to independently byte/sample-validated stored MR values.
    """
    import numpy as np
    if not (np.max(array) > 255 or np.min(array) < -1 or len(np.unique(array)) > 25):
        raise ValueError("official input category Annotation unsupported by MRI subset")
    clipped = np.minimum(np.maximum(array, 0), np.percentile(np.maximum(array, 0), 99.995))
    if not np.isfinite(clipped).all() or np.ptp(clipped) <= 0:
        raise ValueError("degenerate source or post-clipping intensity")


def metadata_shape(shape, expected):
    return (isinstance(shape, (list, tuple)) and len(shape) == len(expected)
            and (shape[0] is None or type(shape[0]) is str or type(shape[0]) is int and shape[0] == 1)
            and all(type(actual) is int and actual == wanted for actual, wanted in zip(shape[1:], expected[1:], strict=True)))


class FakeSession:
    """Deterministic CPU facade test object; does not load or impersonate weights."""
    kind = "fake"

    def __init__(self):
        self.calls = []

    def get_providers(self):
        return ["CPUExecutionProvider"]

    def get_inputs(self):
        from types import SimpleNamespace
        return [SimpleNamespace(name="input", type="tensor(float)", shape=["N", 160, 160, 160, 1])]

    def get_outputs(self):
        from types import SimpleNamespace
        return [SimpleNamespace(name=name, type="tensor(float)", shape=["N", size, size, size, 2])
                for name, size in zip(("conv3d_36", "conv3d_35", "conv3d_34", "conv3d_33"), (160, 80, 40, 20), strict=True)]

    def run(self, outputs, feeds):
        import numpy as np
        self.calls.append({"outputs": outputs, "shape": list(feeds["input"].shape)})
        score = np.clip((feeds["input"][..., 0] - .5) / .5, 0, 1)
        return [np.stack((1 - score, score), axis=-1).astype(np.float32)]


class SessionFacade:
    def __init__(self, session):
        if isinstance(session, RealSessionHandle):
            if session._qualification is not _REAL_FACTORY_QUALIFIED:
                raise ValueError("real runtime handle must be factory-qualified")
            if isinstance(session.session, FakeSession) and session.runtime.get("test_injected_ort") is not True:
                raise ValueError("fake session cannot claim real runtime")
            self.runtime = session.runtime
            if not control.contract_matches(self.runtime, runtime_contract(testing=self.runtime.get("test_injected_ort") is True)):
                raise ValueError("fixed real runtime contract mismatch")
            session = session.session
        elif isinstance(session, FakeSession) and session.kind == "fake":
            self.runtime = None
        else:
            raise ValueError("real sessions require explicit qualified handle; fake object required otherwise")
        if session.get_providers() != ["CPUExecutionProvider"]:
            raise ValueError("fixed CPU provider required")
        inputs, outputs = session.get_inputs(), session.get_outputs()
        if len(inputs) != 1 or inputs[0].name != "input" or inputs[0].type != "tensor(float)" or not metadata_shape(inputs[0].shape, (1, 160, 160, 160, 1)):
            raise ValueError("fixed input metadata mismatch")
        if len(outputs) != 4:
            raise ValueError("fixed four output metadata entries required")
        for item, name, size in zip(outputs, ("conv3d_36", "conv3d_35", "conv3d_34", "conv3d_33"), (160, 80, 40, 20), strict=True):
            if item.name != name or item.type != "tensor(float)" or not metadata_shape(item.shape, (1, size, size, size, 2)):
                raise ValueError("fixed main/auxiliary output metadata mismatch")
        self.session = session
        self.patch_count = 0

    def run(self, outputs, feeds):
        import numpy as np
        if outputs is not None or set(feeds) != {"input"}:
            raise ValueError("official patch call protocol mismatch")
        array = feeds["input"]
        if not isinstance(array, np.ndarray) or array.shape != (1, 160, 160, 160, 1) or array.dtype != np.float32 or not np.isfinite(array).all():
            raise ValueError("model input float32 batch/patch contract mismatch")
        if self.session.get_providers() != ["CPUExecutionProvider"]:
            raise ValueError("provider changed before forward")
        result = self.session.run(["conv3d_36"], {"input": np.ascontiguousarray(array)})
        if not isinstance(result, list) or len(result) != 1:
            raise ValueError("named main output list required")
        if self.session.get_providers() != ["CPUExecutionProvider"]:
            raise ValueError("provider changed after forward")
        control.validate_probabilities(result[0])
        self.patch_count += 1
        return result


def load_functions():
    from experiments import raidionics_pipeline_probe as pipeline
    for relative, expected in pipeline.SOURCE_FILES.items():
        if file_hash(SOURCE_ROOT / relative, MAX_JSON_BYTES) != expected:
            raise ValueError("current cached source mismatch")
    functions, evidence = pipeline.load_functions(SOURCE_ROOT)
    relative = "raidionicsseg/Inference/predictions_reconstruction.py"
    path = SOURCE_ROOT / relative
    if file_hash(path) != pipeline.SOURCE_FILES[relative]:
        raise ValueError("fixed reconstruction source changed")
    text = path.read_text()
    tree = ast.parse(text)
    for name in ("__cut_predictions", "reconstruct_post_predictions"):
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name]
        if len(nodes) != 1:
            raise ValueError("official reconstruction definition missing")
        node = nodes[0]
        pipeline.geometry.validate_node(node)
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), functions)
        evidence.append({"path": relative, "definition": name, "file_sha256": pipeline.SOURCE_FILES[relative],
                         "executed_ast_sha256": hashlib.sha256(ast.dump(node, include_attributes=False).encode()).hexdigest()})
    return functions, digest(evidence)


def resample_guard(image):
    import numpy as np
    corners = np.array([[x, y, z, 1] for x in (0, image.shape[0] - 1) for y in (0, image.shape[1] - 1) for z in (0, image.shape[2] - 1)])
    world = (image.affine @ corners.T)[:3]
    shape = tuple(int(math.ceil(v)) + 1 for v in np.ptp(world, axis=1))
    shape_guard(list(shape), axis_limit=512)
    return shape


def preprocess_image(original, functions):
    import numpy as np

    from experiments import raidionics_dicom_io_probe as io
    foreground, bbox = functions["crop_background_minimum"](original)
    resample_guard(foreground)
    resampled = functions["NibabelResampler"](target_voxel_size=(1, 1, 1), order=1).resample(foreground)
    shape_guard(list(resampled.shape), axis_limit=512)
    clipped = functions["intensity_clipping"](resampled.get_fdata(), io.pipeline.config())
    if not np.isfinite(clipped).all() or np.ptp(clipped) <= 0:
        raise ValueError("degenerate cropped/resampled/clipped intensity")
    normalized = functions["intensity_normalization"](clipped, io.pipeline.config())
    if normalized.dtype != np.float32 or not np.isfinite(normalized).all() or normalized.min() < 0 or normalized.max() > 1:
        raise ValueError("fixed default MRI normalization rejected")
    return foreground, bbox, resampled, normalized


def compute_candidate(frozen, package, output, session, functions, source_scope):
    import numpy as np

    from experiments import raidionics_dicom_io_probe as io
    request, source, affine = load_package(frozen, package)
    bridge = io.pipeline.prepare_bridge(source, affine, request["binding"]["source_digest"])
    output = Path(output)
    output.mkdir(exist_ok=False)
    io.save_nifti(output / "input.nii", bridge["array_xyz"], bridge["affine_ras"])
    original, _ = io.fresh_nifti(output / "input.nii", bridge["array_xyz"].shape, np.float32, bridge["affine_ras"], bridge["array_xyz"])
    foreground, bbox, resampled, normalized = preprocess_image(original, functions)
    is_real = request["execution"] == REAL_EXECUTION
    if is_real != isinstance(session, RealSessionHandle):
        raise ValueError("fake/real request and session mismatch")
    facade = SessionFacade(session)
    probabilities = functions["__run_predictions_patch"](normalized[None, ..., None], facade, io.pipeline.config())
    if probabilities.shape != resampled.shape + (2,) or not np.isfinite(probabilities).all() or probabilities.min() < 0 or probabilities.max() > 1:
        raise ValueError("stitched probabilities uncovered/invalid")
    parameters = io.pipeline.config()
    parameters.system_acceleration = "cpu"
    parameters.training_activation_layer_type = "softmax"
    parameters.predictions_reconstruction_order = "resample_first"
    parameters.predictions_reconstruction_method = "thresholding"
    parameters.training_optimal_thresholds = [.5, .5]
    parameters.gpu_id = "-1"
    channels = functions["reconstruct_post_predictions"](probabilities, parameters, bbox, original, foreground, resampled)
    if channels.shape != original.shape + (2,) or channels.dtype != np.uint8 or not np.isin(channels, (0, 1)).all():
        raise ValueError("official reconstructed binary channels rejected")
    io.save_nifti(output / "candidate.nii", channels[..., 1], original.affine)
    if hashlib.sha256(source.tobytes()).hexdigest() != request["array_sha256"]:
        raise ValueError("original source mutated")
    receipt = {"version": VERSION, "request_digest": frozen.sha256, "source_digest": request["binding"]["source_digest"],
               "geometry_digest": request["binding"]["geometry_digest"], "role_digest": digest(request["role"]),
               "asset_expectation": ASSET, "config": CONFIG, "source_scope": source_scope, "intensity_contract": request["intensity_contract"],
               "input_nifti_sha256": file_hash(output / "input.nii"), "candidate_sha256": file_hash(output / "candidate.nii"),
               "patch_count": facade.patch_count, "mode": "fake-only", "real_session_count": 0, "real_forward_count": 0,
               "omitted": ["full run_pre_processing/extract_foreground orchestration (MR minimum dispatcher statically reviewed, not executed)", "full run_predictions/session/TTA/ensembling",
                           "actual model assets/runtime", "NIfTI official backend writer", "product admission/clinical efficacy"],
               "input_category": "literal pinned Volume predicate on validated stored values; SimpleITK file loader omitted",
               "foreground_dispatch_static_sha256": "3df6c5a52ea41a6369215e1f023fcd88eb2fd5502c2cf0bc88231cc0fcae24dc",
               "reconstruction": "actual pinned reconstruct_post_predictions + CPU __cut_predictions; explicit frozen runtime choices"}
    if is_real:
        receipt.update(mode="real", real_session_count=1, real_forward_count=facade.patch_count, runtime=facade.runtime)
        receipt["omitted"].remove("actual model assets/runtime")
        if facade.runtime["test_injected_ort"]:
            receipt["omitted"].append("actual assets/runtime unproven: mocked ORT contract invocation")
    write_json(output / "receipt.json", receipt)
    return receipt


def validate_candidate(frozen, package, output, expected_receipt, source_scope):
    import numpy as np

    from experiments import raidionics_dicom_io_probe as io
    request, source, affine = load_package(frozen, package)
    bridge = io.pipeline.prepare_bridge(source, affine, request["binding"]["source_digest"])
    output = Path(output)
    receipt = read_json(output / "receipt.json")
    if not control.contract_matches(receipt, expected_receipt):
        raise ValueError("stale or tampered candidate receipt")
    fields = {"version": VERSION, "request_digest": frozen.sha256, "source_digest": request["binding"]["source_digest"],
              "geometry_digest": request["binding"]["geometry_digest"], "role_digest": digest(request["role"]),
              "asset_expectation": ASSET, "config": CONFIG, "source_scope": source_scope, "intensity_contract": request["intensity_contract"],
              "mode": "fake-only", "real_session_count": 0, "real_forward_count": 0}
    if request["execution"] == REAL_EXECUTION:
        fields.update(mode="real", real_session_count=1, real_forward_count=receipt.get("patch_count"), runtime=runtime_contract())
    elif "runtime" in receipt:
        raise ValueError("fake receipt contains real runtime")
    for key, value in fields.items():
        if not control.contract_matches(receipt.get(key), value):
            raise ValueError("independent candidate contract mismatch: " + key)
    if type(receipt.get("patch_count")) is not int or receipt["patch_count"] < 1:
        raise ValueError("patch count missing")
    for name, key in (("input.nii", "input_nifti_sha256"), ("candidate.nii", "candidate_sha256")):
        if file_hash(output / name) != receipt.get(key):
            raise ValueError("candidate/input byte digest mismatch")
    io.fresh_nifti(output / "input.nii", bridge["array_xyz"].shape, np.float32, bridge["affine_ras"], bridge["array_xyz"])
    image, mask = io.fresh_nifti(output / "candidate.nii", bridge["array_xyz"].shape, np.uint8, bridge["affine_ras"], binary=True)
    restored, lps = io.pipeline.restore_bridge(mask, bridge["affine_ras"], bridge, source, affine,
                                             request["binding"]["source_digest"], bridge["binding"])
    # No synthetic truth, lesion count, foreground count, or quality oracle here.
    return {"accepted": True, "request_digest": frozen.sha256, "candidate_sha256": receipt["candidate_sha256"],
            "source_shape_zyx": list(restored.shape), "source_affine_lps": lps.tolist(),
            "serialized_affine_delta": float(np.max(np.abs(image.affine - bridge["affine_ras"]))),
            "scope": "source/geometry/binary/digest consistency only; candidate requires review"}


def receipt_base(job, path):
    return {"version": VERSION, "stage": job["stage"], "nonce": job["nonce"], "pid": os.getpid(),
            "pgid": os.getpgrp(), "python": sys.executable, "job_sha256": file_hash(path),
            "request_digest": digest(job.get("request", job.get("intent"))), "code_sha256": job["code_sha256"],
            "real_session_count": 0, "real_forward_count": 0}


def check_receipt(result, job, pid, job_hash):
    stage = job["stage"]
    intent = job.get("intent")
    real = intent is not None and intent["mode"] == "real"
    expected = {"version": VERSION, "stage": stage, "nonce": job["nonce"], "pid": pid,
                "pgid": pid, "python": job["python"], "job_sha256": job_hash,
                "request_digest": digest(job.get("request", intent)), "code_sha256": job["code_sha256"],
                "real_session_count": 1 if real and stage == "compute" else 0,
                "real_forward_count": 0,
                "status": "prepared_source" if stage == "prepare" else ("computed_real" if real else "computed_fake_only") if stage == "compute" else "verified_real" if real else "verified_fake_only"}
    if stage == "prepare":
        keys = {"prepared_request", "prepared_file_sha256", "source_file_sha256"}
        if set(result) != set(expected) | keys:
            raise ValueError("incomplete prepare receipt")
        frozen = FrozenRequest(json_bytes(result["prepared_request"]))
        prepared = frozen.payload
        for key, value in (("source_intent", intent), ("source_intent_digest", digest(intent)), ("code_sha256", job["code_sha256"]),
                           ("config", CONFIG), ("asset_expectation", ASSET),
                           ("execution", REAL_EXECUTION if real else "fake-only-real-disabled")):
            if not control.contract_matches(prepared.get(key), value):
                raise ValueError("independent prepared request mismatch: " + key)
        for key in ("prepared_file_sha256", "source_file_sha256"):
            if type(result[key]) is not str or re.fullmatch("[0-9a-f]{64}", result[key]) is None:
                raise ValueError("prepare file digest missing")
        if (result["prepared_file_sha256"] != frozen.sha256 or prepared.get("source_file_sha256") != result["source_file_sha256"]
                or prepared["role"]["record_digest"] != intent["role_record"]["sha256"]):
            raise ValueError("prepare independent file/role binding mismatch")
    else:
        if set(result) != set(expected) | {"candidate"}:
            raise ValueError("incomplete stage receipt")
        candidate = result["candidate"]
        hashes = {"request_digest", "input_nifti_sha256", "candidate_sha256", "receipt_sha256", "source_scope"}
        extras = {"patch_count", "runtime", "producer_session_count", "producer_forward_count"} if intent is not None else set()
        if not isinstance(candidate, dict) or set(candidate) != hashes | extras:
            raise ValueError("incomplete candidate receipt")
        if any(type(candidate[k]) is not str or re.fullmatch("[0-9a-f]{64}", candidate[k]) is None for k in hashes):
            raise ValueError("candidate receipt requires strict SHA256 fields")
        if candidate["request_digest"] != expected["request_digest"]:
            raise ValueError("candidate request mismatch")
        if intent is not None:
            if type(candidate["patch_count"]) is not int or candidate["patch_count"] < 1:
                raise ValueError("candidate patch count invalid")
            if (type(candidate["producer_session_count"]) is not int or candidate["producer_session_count"] != int(real)
                    or type(candidate["producer_forward_count"]) is not int
                    or candidate["producer_forward_count"] != (candidate["patch_count"] if real else 0)
                    or (real and (not isinstance(candidate["runtime"], dict) or candidate["runtime"].get("test_injected_ort") is not False))
                    or (not real and candidate["runtime"] is not None)):
                raise ValueError("producer mode/runtime/session/forward mismatch")
            if real and stage == "compute":
                expected["real_forward_count"] = candidate["patch_count"]
    for key, value in expected.items():
        if not control.contract_matches(result.get(key), value):
            raise ValueError("stage receipt mismatch: " + key)


def worker(path):
    global _ACTIVE_COMPUTE_REQUEST
    path = Path(path).absolute()
    root = path.parent
    try:
        job = read_json(path)
        stage, nonce = job.get("stage"), job.get("nonce")
        if (stage not in ("prepare", "compute", "verify") or type(nonce) is not str or not re.fullmatch("[0-9a-f]{32}", nonce)
                or path.name != stage + "-job.json" or job.get("output") != str(root / "output")):
            raise ValueError("invalid basic stage/nonce/path")
        ready = {"nonce": nonce, "pid": os.getpid(), "pgid": os.getpgrp(), "stage": stage}
        write_json(root / (stage + "-ready.json"), ready)
        if sys.stdin.readline() != "GO " + nonce + "\n":
            raise ValueError("missing nonce-bound GO")
        intent = SourceIntent(json_bytes(job["intent"])) if "intent" in job else None
        real = intent is not None and intent.payload["mode"] == "real"
        if (job["python"] != sys.executable or job["code_sha256"] != code_hashes()
                or any(os.environ.get(k) != v for k, v in THREAD_ENV.items())
                or job.get("mode") != ("real" if real else "fake-only")
                or (intent is not None and job.get("package") != str(root / "package"))):
            raise ValueError("current code/environment/explicit mode mismatch")
        write_json(root / (stage + "-started.json"), ready)
        result = receipt_base(job, path)
        if stage == "prepare":
            if intent is None:
                raise ValueError("prepare requires explicit source intent")
            frozen = prepare_intent(intent, job["package"])
            result.update(status="prepared_source", prepared_request=frozen.payload,
                          prepared_file_sha256=file_hash(Path(job["package"]) / "request.json", MAX_JSON_BYTES),
                          source_file_sha256=file_hash(Path(job["package"]) / "source.npy"))
        else:
            frozen = FrozenRequest(json_bytes(job["request"]))
            if intent is not None and (frozen.payload.get("source_intent") != intent.payload
                                      or frozen.payload.get("source_intent_digest") != intent.sha256):
                raise ValueError("prepared request and independent intent mismatch")
            functions, scope = load_functions()
            output = Path(job["output"])
            if stage == "compute":
                _ACTIVE_COMPUTE_REQUEST = frozen.sha256 if real else None
                session = create_real_session(frozen, job["package"], root / "model") if real else FakeSession()
                compute_candidate(frozen, job["package"], output, session, functions, scope)
            else:
                expected = job["expected_candidate"]
                if file_hash(output / "receipt.json", MAX_JSON_BYTES) != expected["receipt_sha256"]:
                    raise ValueError("producer candidate receipt changed")
                if intent is not None:
                    verify_intent_source(intent, frozen)
                receipt = read_json(output / "receipt.json")
                validate_candidate(frozen, job["package"], output, receipt, scope)
            receipt = read_json(output / "receipt.json")
            candidate = {"request_digest": frozen.sha256, "input_nifti_sha256": file_hash(output / "input.nii"),
                         "candidate_sha256": file_hash(output / "candidate.nii"),
                         "receipt_sha256": file_hash(output / "receipt.json", MAX_JSON_BYTES), "source_scope": scope}
            if intent is not None:
                candidate.update(patch_count=receipt["patch_count"], runtime=receipt.get("runtime"),
                                 producer_session_count=receipt["real_session_count"], producer_forward_count=receipt["real_forward_count"])
            if stage == "verify" and not control.contract_matches(candidate, job["expected_candidate"]):
                raise ValueError("independent observed candidate differs from producer snapshot")
            result.update(status=("computed_real" if real else "computed_fake_only") if stage == "compute" else "verified_real" if real else "verified_fake_only", candidate=candidate)
            if real and stage == "compute":
                result.update(real_session_count=1, real_forward_count=receipt["patch_count"])
        write_json(root / (stage + "-result.json"), result)
        return 0
    except Exception as error:
        print(json.dumps({"error": str(error)}))
        return 2
    finally:
        _ACTIVE_COMPUTE_REQUEST = None


def limit_child_files():
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_IMAGE_BYTES, MAX_IMAGE_BYTES))


def supervised_stage(job, job_path, *, python, deadline, start, rss_limit, interval, sampler, command_factory):
    stage = job["stage"]
    root = job_path.parent
    summary = {"stage": stage, "status": "blocked", "go_sent": False, "rss_samples": []}
    process = None
    last_sample = time.monotonic()
    next_sample = last_sample
    cleanup = {"process_group_absent": True, "leader_reaped": True}
    job_hash = file_hash(job_path)

    def record_sample(rss, measured):
        nonlocal last_sample
        samples = summary["rss_samples"]
        samples.append({"elapsed_seconds": measured - start, "rss_bytes": rss})
        if len(samples) > 128:
            del samples[1]  # Keep initialsample plus latest127; total/peak retained.
        summary["rss_sample_count"] = summary.get("rss_sample_count", 0) + 1
        summary["peak_group_rss_bytes"] = max(summary.get("peak_group_rss_bytes", 0), rss)
        summary["max_sample_gap_seconds"] = max(summary.get("max_sample_gap_seconds", 0.), measured - last_sample)
        last_sample = measured

    env = dict(os.environ, **THREAD_ENV, PYTHONDONTWRITEBYTECODE="1", CUDA_VISIBLE_DEVICES="")
    with (root / (stage + "-stdout.log")).open("x") as stdout, (root / (stage + "-stderr.log")).open("x") as stderr:
        try:
            command = command_factory(stage, job_path) if command_factory else [python, str(Path(__file__).absolute()), "--hidden-worker", str(job_path)]
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr, env=env,
                                       start_new_session=True, preexec_fn=limit_child_files, text=True)
            summary["pgid"] = process.pid
            if os.getpgid(process.pid) != process.pid or process.pid == os.getpgrp():
                raise ValueError("child group not independently isolated")
            while True:
                now = time.monotonic()
                if now >= deadline:
                    summary.update(status="time_out", error="shared supervised deadline reached")
                    break
                if process.poll() is not None:
                    if process.returncode != 0 or not summary["go_sent"] or not summary["rss_samples"]:
                        summary.update(status="runtime_failure", error="child exited without complete guarded success")
                    else:
                        summary["status"] = "pending_receipt"
                    break
                if now >= next_sample:
                    rss = sampler(process.pid, min(2., max(.001, deadline - now)))
                    if type(rss) is not int or rss < 0:
                        raise RuntimeError("RSS monitor must return nonnegative integer bytes")
                    measured = time.monotonic()
                    record_sample(rss, measured)
                    if measured >= deadline or rss >= rss_limit:
                        summary.update(status="time_out" if measured >= deadline else "resource_limited",
                                       error="deadline/RSS stop line reached")
                        break
                    next_sample = measured + interval
                ready_path = root / (stage + "-ready.json")
                if not summary["go_sent"] and ready_path.exists():
                    ready = read_json(ready_path)
                    if not control.contract_matches(ready, {"nonce": job["nonce"], "pid": process.pid, "pgid": process.pid, "stage": stage}):
                        raise ValueError("READY contract mismatch")
                    # Fresh separate group sample beforeGO, withpostsampledeadlinecheck.
                    rss = sampler(process.pid, min(2., max(.001, deadline - time.monotonic())))
                    if type(rss) is not int or rss < 0:
                        raise RuntimeError("RSS monitor invalid before GO")
                    measured = time.monotonic()
                    record_sample(rss, measured)
                    if measured >= deadline or rss >= rss_limit:
                        summary.update(status="time_out" if measured >= deadline else "resource_limited", error="budget reached before GO")
                        break
                    process.stdin.write(f"GO {job['nonce']}\n")
                    process.stdin.flush()
                    summary["go_sent"] = True
                    next_sample = measured + interval
                time.sleep(min(.01, max(0., deadline - time.monotonic())))
        except KeyboardInterrupt:
            summary.update(status="cancelled", error="supervisor cancelled")
        except Exception as error:
            summary.update(status="blocked", error=f"{type(error).__name__}: {error}")
        finally:
            if process:
                with control.scoped_cancel_signals(ignore=True):
                    try:
                        cleanup = control.cleanup_group(process, grace=.2)
                    except OSError as error:
                        cleanup = {"process_group_absent": False, "leader_reaped": False, "error": str(error)}
                summary["exit_code"] = process.returncode
                if process.stdin:
                    process.stdin.close()
    summary["cleanup"] = cleanup
    if not cleanup["process_group_absent"] or not cleanup["leader_reaped"]:
        summary.update(status="blocked", error="group cleanup not confirmed")
    elif summary["status"] == "pending_receipt":
        try:
            receipt = read_json(root / (stage + "-result.json"))
            check_receipt(receipt, job, process.pid, job_hash)
            summary.update(status="stage_accepted", receipt=receipt)
        except Exception as error:
            summary.update(status="runtime_failure", error="receipt rejected: " + str(error))
    if time.monotonic() >= deadline:
        summary.update(status="time_out", error="deadline reached before receipt acceptance/cleanup")
        summary.pop("receipt", None)
    return summary



def _supervise(frozen, package, run_dir, *, python="/opt/miniconda3/envs/dicom_gui/bin/python", timeout=900.,
                   rss_limit=16 * 1024**3, interval=.5, sampler=control.sample_rss, command_factory=None):
    """Shared supervision; parent handles only bounded intent/request/receipt JSON.

    Source reload, hashing, scientific preparation and independent validation run
    after GO in separate watched groups under one total budget. Test injections
    are library-only; no external worker or real execution CLI fallback exists.
    """
    intent_path = isinstance(frozen, SourceIntent)
    real = intent_path and frozen.payload["mode"] == "real"
    if (not isinstance(frozen, FrozenRequest) or type(timeout) not in (int, float) or not 0 < timeout <= 900
            or type(rss_limit) is not int or not 0 < rss_limit <= 16 * 1024**3
            or type(interval) not in (int, float) or not 0 < interval <= .5):
        raise ValueError("invalid frozen request or expanded supervision budget")
    python = control.absolute_python(python)
    root = Path(run_dir).absolute()
    if root.is_symlink() or any(p.is_symlink() for p in root.parents):
        raise ValueError("run directory cannot traverse symlinks")
    root.mkdir(exist_ok=False)
    start = time.monotonic()
    deadline = start + timeout
    job = {"stage": "prepare" if intent_path else "compute", "nonce": uuid.uuid4().hex, "python": python, "mode": "real" if real else "fake-only",
           "package": str(root / "package") if intent_path else str(Path(package).absolute()), "output": str(root / "output"),
           "intent" if intent_path else "request": frozen.payload, "code_sha256": code_hashes()}
    summary = {"version": VERSION, "status": "blocked", "stages": [], "attempt_count": 1,
               "request_digest": frozen.sha256, "timeout_seconds": timeout, "rss_stop_line_bytes": rss_limit,
               "rss_is_sampled_not_hard_cap": True, "log_file_limit_bytes": MAX_IMAGE_BYTES,
               "monitor_kind": "real_ps_group_rss" if sampler is control.sample_rss else "injected_test_sampler",
               "mode": "real" if real else "fake",
               "limitations": ["explicit capability is not user authorization; technical result needs review", "technical consistency is not model quality or authenticated execution",
                               "RSS samples miss transient peaks; supervisor crash/SIGKILL has no external cleanup watchdog"]}
    with control.scoped_cancel_signals():
        try:
            for stage in (("prepare", "compute", "verify") if intent_path else ("compute", "verify")):
                job = dict(job, stage=stage)
                path = root / (stage + "-job.json")
                write_json(path, job)
                result = supervised_stage(job, path, python=python, deadline=deadline, start=start,
                                          rss_limit=rss_limit, interval=interval, sampler=sampler, command_factory=command_factory)
                summary["stages"].append(result)
                if result["status"] != "stage_accepted":
                    summary.update(status=result["status"], error=result.get("error"))
                    break
                if stage == "prepare":
                    job["request"] = copy.deepcopy(result["receipt"]["prepared_request"])
                    summary["prepared_request_digest"] = digest(job["request"])
                elif stage == "compute":
                    job["expected_candidate"] = copy.deepcopy(result["receipt"]["candidate"])
                elif not control.contract_matches(result["receipt"]["candidate"], job["expected_candidate"]):
                    summary.update(status="runtime_failure", error="verified candidate differs from independent producer snapshot")
                else:
                    summary["status"] = "accepted_general_real_technical_only" if real else SUCCESS
        except KeyboardInterrupt:
            summary.update(status="cancelled", error="supervisor cancelled between stages")
        except Exception as error:
            summary.update(status="blocked", error=str(error))
    if time.monotonic() >= deadline:
        summary.update(status="time_out", error="shared deadline reached including validation/cleanup")
    summary["full_wall_seconds"] = time.monotonic() - start
    summary["overall_accepted"] = summary["status"] == ("accepted_general_real_technical_only" if real else SUCCESS)
    write_json(root / "supervisor.json", summary)
    return summary


def supervise_fake(frozen, package, run_dir, **options):
    """Compatible two-stage fake-only helper; initial freeze is unsupervised."""
    if isinstance(frozen, SourceIntent) or frozen.payload.get("execution") != "fake-only-real-disabled":
        raise ValueError("legacy helper accepts frozen fake package only")
    return _supervise(frozen, package, run_dir, **options)


def supervise_source_intent(intent, run_dir, *, mode="fake", **options):
    """Three monitored stages, no retry; complete intent/mode is not authorization."""
    if not isinstance(intent, SourceIntent) or mode not in ("fake", "real") or mode != intent.payload["mode"]:
        raise ValueError("complete intent and matching explicit mode required")
    return _supervise(intent, None, run_dir, **options)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hidden-worker", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--real", action="store_true", help="insufficient alone; explicit source intent/mode required")
    parser.add_argument("--source-intent", type=Path)
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--mode", choices=("fake", "real"), default="fake")
    args = parser.parse_args(argv)
    if args.hidden_worker and not args.real and not args.source_intent:
        return worker(args.hidden_worker)
    if args.source_intent and args.run_dir and not args.real and not args.hidden_worker:
        try:
            intent = SourceIntent(json_bytes(read_json(args.source_intent)))
            result = supervise_source_intent(intent, args.run_dir, mode=args.mode)
            print(json.dumps({"status": result["status"], "overall_accepted": result["overall_accepted"]}))
            return 0 if result["overall_accepted"] else 2
        except Exception as error:
            print(json.dumps({"status": "blocked", "error": str(error)}))
            return 2
    print(json.dumps({"status": "blocked", "error": "real execution disabled without complete explicit source intent/mode", "real_session_count": 0}))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
