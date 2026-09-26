"""Prepared general Raidionics case contract, FakeSession execution only.

prepare_package is an UNSUPERVISED helper for an already supplied SeriesVolume.
The supervised path consumes its independently frozen metadata and bounds all
large input, source parsing, compute, reload and validation work in children.
No ORT import, weights read, real session factory or real execution CLI exists.
"""
from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import json
import math
import os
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

VERSION = "raidionics-general-case-fake-v1"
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


def source_key(series):
    """Unsupervised source rebuild, without routing through another model's gates."""
    import numpy as np

    from study_data import SeriesVolume
    from tumor_model_admission import SourceBinding
    if not isinstance(series, SeriesVolume):
        raise ValueError("SeriesVolume required")
    rebuilt = SeriesVolume.from_datasets(series.datasets)
    if (rebuilt.modality != "MR" or rebuilt.affine is None or rebuilt.source_binding is None
            or rebuilt.geometry_binding is None or rebuilt.intensity_unit != "stored"
            or not np.array_equal(rebuilt.volume, series.volume) or not np.array_equal(rebuilt.affine, series.affine)
            or rebuilt.source_binding != series.source_binding or rebuilt.geometry_binding != series.geometry_binding):
        raise ValueError("source rebuild/identity/geometry rejected")
    shape_guard(list(rebuilt.volume.shape))
    from experiments import raidionics_pipeline_probe as pipeline
    pipeline.validate_affine(rebuilt.affine)
    pairs = []
    for ds in rebuilt.datasets:
        if hasattr(ds, "ModalityLUTSequence") or hasattr(ds, "RealWorldValueMappingSequence"):
            raise ValueError("unsupported MR intensity transform")
        try:
            pair = [float(ds.RescaleSlope), float(ds.RescaleIntercept)]
        except (AttributeError, TypeError, ValueError) as error:
            raise ValueError("explicit identity MR rescale required") from error
        if not np.isfinite(pair).all() or pair != [1., 0.]:
            raise ValueError("explicit identity MR rescale required")
        pairs.append({"sop": str(ds.SOPInstanceUID), "rescale": pair})
    volume_guard(rebuilt.volume)
    clipped = np.maximum(rebuilt.volume, 0)
    clipped = np.minimum(clipped, np.percentile(clipped, 99.995))
    if np.ptp(clipped) <= 0:
        raise ValueError("degenerate source or post-clipping intensity")
    key = SourceBinding(rebuilt.study_uid, rebuilt.series_uid, rebuilt.source_binding["digest"],
                        digest(rebuilt.geometry_binding), digest([str(ds.SOPInstanceUID) for ds in rebuilt.datasets]))
    return rebuilt, key, pairs


def prepare_package(series, evidence, directory):
    """UNSUPERVISED freeze helper; callers must authorize any source they supply."""
    import numpy as np

    from tumor_model_admission import qualify_contrast_enhanced_t1
    source, key, pairs = source_key(series)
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
               "role": {"state": evidence.state.value, "sequence": evidence.sequence, "basis": evidence.basis,
                        "record_digest": evidence.record_digest, "source_binding": asdict(key)},
               "array_sha256": hashlib.sha256(array.tobytes()).hexdigest(), "source_file_sha256": file_hash(directory / "source.npy")}
    frozen = FrozenRequest(json_bytes(request))
    write_json(directory / "request.json", request)
    return frozen


def validate_request(request):
    from tumor_model_admission import (
        MRISequenceEvidence,
        SequenceEvidenceState,
        SourceBinding,
        qualify_contrast_enhanced_t1,
    )
    for key, value in (("version", VERSION), ("execution", "fake-only-real-disabled"), ("asset_expectation", ASSET),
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
    if (source["study_uid"] != key.study_instance_uid or source["series_uid"] != key.series_instance_uid
            or source["shape"] != request["shape_zyx"] or len(source["frames"]) != request["shape_zyx"][0]
            or digest(request["geometry_binding"]) != key.geometry_digest
            or request["geometry_binding"]["affine_lps"] != request["affine_lps"]
            or digest([frame["sop"] for frame in source["frames"]]) != key.ordered_sop_digest):
        raise ValueError("source/geometry/ordered SOP contract mismatch")
    if (digest(request["rescale"]) != request["rescale_digest"]
            or [r["sop"] for r in request["rescale"]] != [f["sop"] for f in source["frames"]]
            or any(r["rescale"] != [1., 0.] for r in request["rescale"])):
        raise ValueError("frozen identity MR rescale mismatch")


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
        if not isinstance(session, FakeSession) or session.kind != "fake":
            raise ValueError("real sessions/factories disabled in this milestone")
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
        result = self.session.run(["conv3d_36"], {"input": np.ascontiguousarray(array)})
        if not isinstance(result, list) or len(result) != 1:
            raise ValueError("named main output list required")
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


def compute_candidate(frozen, package, output, session, functions, source_scope):
    import numpy as np

    from experiments import raidionics_dicom_io_probe as io
    request, source, affine = load_package(frozen, package)
    bridge = io.pipeline.prepare_bridge(source, affine, request["binding"]["source_digest"])
    output = Path(output)
    output.mkdir(exist_ok=False)
    io.save_nifti(output / "input.nii", bridge["array_xyz"], bridge["affine_ras"])
    original, _ = io.fresh_nifti(output / "input.nii", bridge["array_xyz"].shape, np.float32, bridge["affine_ras"], bridge["array_xyz"])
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
               "asset_expectation": ASSET, "config": CONFIG, "source_scope": source_scope,
               "input_nifti_sha256": file_hash(output / "input.nii"), "candidate_sha256": file_hash(output / "candidate.nii"),
               "patch_count": facade.patch_count, "mode": "fake-only", "real_session_count": 0, "real_forward_count": 0,
               "omitted": ["full run_pre_processing/extract_foreground orchestration (MR minimum dispatcher statically reviewed, not executed)", "full run_predictions/session/TTA/ensembling",
                           "actual model assets/runtime", "NIfTI official backend writer", "product admission/clinical efficacy"],
               "input_category": "literal pinned Volume predicate on validated stored values; SimpleITK file loader omitted",
               "foreground_dispatch_static_sha256": "3df6c5a52ea41a6369215e1f023fcd88eb2fd5502c2cf0bc88231cc0fcae24dc",
               "reconstruction": "actual pinned reconstruct_post_predictions + CPU __cut_predictions; explicit frozen runtime choices"}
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
              "asset_expectation": ASSET, "config": CONFIG, "source_scope": source_scope,
              "mode": "fake-only", "real_session_count": 0, "real_forward_count": 0}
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
            "request_digest": digest(job["request"]), "code_sha256": job["code_sha256"],
            "real_session_count": 0, "real_forward_count": 0}


def check_receipt(result, job, pid, job_hash):
    expected = {"version": VERSION, "stage": job["stage"], "nonce": job["nonce"], "pid": pid,
                "pgid": pid, "python": job["python"], "job_sha256": job_hash,
                "request_digest": digest(job["request"]), "code_sha256": job["code_sha256"],
                "real_session_count": 0, "real_forward_count": 0,
                "status": "computed_fake_only" if job["stage"] == "compute" else "verified_fake_only"}
    if set(result) != set(expected) | {"candidate"}:
        raise ValueError("incomplete stage receipt")
    for key, value in expected.items():
        if not control.contract_matches(result[key], value):
            raise ValueError("stage receipt mismatch: " + key)
    candidate = result["candidate"]
    if not isinstance(candidate, dict) or set(candidate) != {"request_digest", "input_nifti_sha256", "candidate_sha256", "receipt_sha256", "source_scope"}:
        raise ValueError("incomplete candidate receipt")
    if any(type(value) is not str or re.fullmatch("[0-9a-f]{64}", value) is None for value in candidate.values()):
        raise ValueError("candidate receipt requires strict SHA256 fields")
    if candidate["request_digest"] != expected["request_digest"]:
        raise ValueError("candidate request mismatch")


def worker(path):
    path = Path(path).absolute()
    root = path.parent
    try:
        job = read_json(path)
        stage, nonce = job.get("stage"), job.get("nonce")
        if (stage not in ("compute", "verify") or type(nonce) is not str or not re.fullmatch("[0-9a-f]{32}", nonce)
                or path.name != stage + "-job.json" or job.get("output") != str(root / "output")):
            raise ValueError("invalid basic stage/nonce/path")
        ready = {"nonce": nonce, "pid": os.getpid(), "pgid": os.getpgrp(), "stage": stage}
        write_json(root / (stage + "-ready.json"), ready)
        if sys.stdin.readline() != "GO " + nonce + "\n":
            raise ValueError("missing nonce-bound GO")
        if (job["python"] != sys.executable or job["code_sha256"] != code_hashes()
                or any(os.environ.get(k) != v for k, v in THREAD_ENV.items()) or job.get("mode") != "fake-only"):
            raise ValueError("current code/environment/fake-mode mismatch")
        frozen = FrozenRequest(json_bytes(job["request"]))
        write_json(root / (stage + "-started.json"), ready)
        functions, scope = load_functions()
        output = Path(job["output"])
        if stage == "compute":
            compute_candidate(frozen, job["package"], output, FakeSession(), functions, scope)
        else:
            expected = job["expected_candidate"]
            if file_hash(output / "receipt.json", MAX_JSON_BYTES) != expected["receipt_sha256"]:
                raise ValueError("producer candidate receipt changed")
            receipt = read_json(output / "receipt.json")
            validate_candidate(frozen, job["package"], output, receipt, scope)
        receipt = read_json(output / "receipt.json")
        candidate = {"request_digest": frozen.sha256, "input_nifti_sha256": file_hash(output / "input.nii"),
                     "candidate_sha256": file_hash(output / "candidate.nii"),
                     "receipt_sha256": file_hash(output / "receipt.json", MAX_JSON_BYTES), "source_scope": scope}
        if stage == "verify" and not control.contract_matches(candidate, job["expected_candidate"]):
            raise ValueError("independent observed candidate differs from producer snapshot")
        result = receipt_base(job, path)
        result.update(status="computed_fake_only" if stage == "compute" else "verified_fake_only", candidate=candidate)
        write_json(root / (stage + "-result.json"), result)
        return 0
    except Exception as error:
        print(json.dumps({"error": str(error)}))
        return 2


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



def supervise_fake(frozen, package, run_dir, *, python="/opt/miniconda3/envs/dicom_gui/bin/python", timeout=900.,
                   rss_limit=16 * 1024**3, interval=.5, sampler=control.sample_rss, command_factory=None):
    """Supervised fake preparation only; parent handles bounded request/receipt JSON.

    Source reload, hashing, scientific preparation and independent validation run
    after GO in separate watched groups under one total budget. Test injections
    are library-only; no external worker or real execution CLI fallback exists.
    """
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
    job = {"stage": "compute", "nonce": uuid.uuid4().hex, "python": python, "mode": "fake-only",
           "package": str(Path(package).absolute()), "output": str(root / "output"),
           "request": frozen.payload, "code_sha256": code_hashes()}
    summary = {"version": VERSION, "status": "blocked", "stages": [], "attempt_count": 1,
               "request_digest": frozen.sha256, "timeout_seconds": timeout, "rss_stop_line_bytes": rss_limit,
               "rss_is_sampled_not_hard_cap": True, "log_file_limit_bytes": MAX_IMAGE_BYTES,
               "monitor_kind": "real_ps_group_rss" if sampler is control.sample_rss else "injected_test_sampler",
               "limitations": ["fake only; no weights/session/real forward", "technical consistency is not model quality or authenticated execution",
                               "RSS samples miss transient peaks; supervisor crash/SIGKILL has no external cleanup watchdog"]}
    with control.scoped_cancel_signals():
        try:
            for stage in ("compute", "verify"):
                job = dict(job, stage=stage)
                path = root / (stage + "-job.json")
                write_json(path, job)
                result = supervised_stage(job, path, python=python, deadline=deadline, start=start,
                                          rss_limit=rss_limit, interval=interval, sampler=sampler, command_factory=command_factory)
                summary["stages"].append(result)
                if result["status"] != "stage_accepted":
                    summary.update(status=result["status"], error=result.get("error"))
                    break
                if stage == "compute":
                    job["expected_candidate"] = copy.deepcopy(result["receipt"]["candidate"])
                elif not control.contract_matches(result["receipt"]["candidate"], job["expected_candidate"]):
                    summary.update(status="runtime_failure", error="verified candidate differs from independent producer snapshot")
                else:
                    summary["status"] = SUCCESS
        except KeyboardInterrupt:
            summary.update(status="cancelled", error="supervisor cancelled between stages")
        except Exception as error:
            summary.update(status="blocked", error=str(error))
    if time.monotonic() >= deadline:
        summary.update(status="time_out", error="shared deadline reached including validation/cleanup")
    summary["full_wall_seconds"] = time.monotonic() - start
    summary["overall_accepted"] = summary["status"] == SUCCESS
    write_json(root / "supervisor.json", summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hidden-worker", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--real", action="store_true", help="disabled boundary; never creates a real session")
    args = parser.parse_args(argv)
    if args.hidden_worker and not args.real:
        return worker(args.hidden_worker)
    print(json.dumps({"status": "blocked", "error": "real execution disabled; fake preparation is library-only", "real_session_count": 0}))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
