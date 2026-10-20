"""NIfTI-only CPU session factory for a future monitored research worker.

This is a capability, not permission to run a case. A worker must bind the
active compute context after its supervised GO. Importing this module neither
reads the fixed model asset nor imports onnxruntime.
"""
from __future__ import annotations

import hashlib
import importlib
import stat
from dataclasses import dataclass
from pathlib import Path

from experiments import raidionics_case_runner as pinned
from experiments import raidionics_cpu_patch_probe as control
from experiments import raidionics_nifti_case_runner as scientific
from experiments import raidionics_nifti_intent as nifti

_COMPUTE_QUALIFIED = object()
_HANDLE_QUALIFIED = object()
_ACTIVE_COMPUTE_CONTEXT = None  # Set only by a future monitored compute worker after GO.


@dataclass(frozen=True)
class NiftiComputeContext:
    """A worker-local capability bound to one intent and complete prepare claim."""

    intent_sha256: str
    prepare_sha256: str
    _qualification: object = None


@dataclass(frozen=True)
class NiftiCpuSessionHandle:
    session: object
    runtime: dict
    observed_runtime: dict
    intent_sha256: str
    prepare_sha256: str
    asset: dict
    staged_model_sha256: str
    test_injected: bool
    sequential_mode: object = None
    _qualification: object = None
    staging_directory: Path | None = None
    staging_identity: tuple[int, int] | None = None


def _check_context(intent, expected_prepare, context):
    # This check precedes fresh source I/O, staging, and the lazy ORT import.
    if type(intent) is not nifti.NiftiSourceIntent:
        raise ValueError("NIfTI source intent required")
    nifti.require_sealed_intent(intent)
    if type(expected_prepare) is not dict or type(context) is not NiftiComputeContext:
        raise ValueError("matching NIfTI compute context and prepare claim required")
    if (context is not _ACTIVE_COMPUTE_CONTEXT or context._qualification is not _COMPUTE_QUALIFIED
            or context.intent_sha256 != intent.sha256
            or context.prepare_sha256 != scientific._json_digest(expected_prepare)):
        raise ValueError("matching monitored NIfTI compute context required")


def _directory_identity(directory):
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("staging directory identity changed")
    return info.st_dev, info.st_ino


def _cleanup_owned_staging(directory, identity):
    directory = pinned.safe_path(Path(directory))
    if _directory_identity(directory) != identity:
        raise ValueError("staging directory ownership changed; refusing cleanup")
    model = directory / "model.onnx"
    if model.is_file() or model.is_symlink():
        model.unlink()
    directory.rmdir()


def create_nifti_cpu_session(intent, expected_prepare, context, directory, *,
                             ort_module=None, stage_model=None):
    """Qualify fresh NIfTI preparation before fixed asset staging or ORT import.

    Injected ORT/staging is exclusively a test seam. Its handle is marked and
    cannot pass the production facade gate. This factory performs no forward.
    """
    _check_context(intent, expected_prepare, context)
    if (ort_module is None) != (stage_model is None):
        raise ValueError("test ORT and test staging must be injected together")
    test_injected = ort_module is not None
    nifti.require_sealed_intent(intent, real=not test_injected)
    if test_injected and not callable(stage_model):
        raise ValueError("test stage callable required")

    observed_prepare = scientific._prepare_claim(scientific._prepare(intent))
    if observed_prepare != expected_prepare:
        raise ValueError("fresh NIfTI prepare claim differs before asset staging")

    directory = pinned.safe_path(Path(directory).absolute())
    zip_path = pinned.safe_path(control.FIXED_ZIP)
    if directory.exists() or directory.is_symlink():
        raise ValueError("fresh model staging directory required")
    directory.mkdir(mode=0o700)
    identity = _directory_identity(directory)
    try:
        return _create_staged_session(intent, observed_prepare, directory, identity,
                                      test_injected, ort_module, stage_model, zip_path)
    except BaseException:
        _cleanup_owned_staging(directory, identity)
        raise


def _create_staged_session(intent, observed_prepare, directory, identity,
                           test_injected, ort_module, stage_model, zip_path):
    stage = stage_model if test_injected else control.stage_model
    model = pinned.safe_path(Path(stage(zip_path, directory)))
    if model != directory / "model.onnx" or not model.is_file():
        raise ValueError("staged model path must be the fixed local member")
    if not test_injected:
        control.digest_file(model, pinned.ASSET["onnx_bytes"], pinned.ASSET["onnx_sha256"])
    model_sha256 = hashlib.sha256(model.read_bytes()).hexdigest() if test_injected else pinned.ASSET["onnx_sha256"]

    ort = ort_module if test_injected else importlib.import_module("onnxruntime")
    if ort.__version__ != control.ORT_VERSION or "CPUExecutionProvider" not in ort.get_available_providers():
        raise ValueError("fixed ORT version and CPU availability required")
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    session = ort.InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"])
    session.disable_fallback()
    if not test_injected and (not isinstance(ort.InferenceSession, type)
                              or not isinstance(session, ort.InferenceSession)):
        raise ValueError("actual ORT session type required")
    actual = session.get_session_options()
    if (type(actual.intra_op_num_threads) is not int or actual.intra_op_num_threads != 1
            or type(actual.inter_op_num_threads) is not int or actual.inter_op_num_threads != 1
            or actual.execution_mode != ort.ExecutionMode.ORT_SEQUENTIAL
            or getattr(session, "_enable_fallback", None) is not False):
        raise ValueError("actual CPU session options or fallback differ")
    runtime = pinned.runtime_contract(testing=test_injected)
    facade = pinned.SessionFacade(pinned.RealSessionHandle(session, runtime, pinned._REAL_FACTORY_QUALIFIED))
    if facade.session is not session:
        raise ValueError("session metadata qualification failed")
    observed_runtime = {
        "onnxruntime": ort.__version__, "providers": session.get_providers(),
        "intra_op_num_threads": actual.intra_op_num_threads,
        "inter_op_num_threads": actual.inter_op_num_threads,
        "execution_mode": "ORT_SEQUENTIAL", "fallback_disabled": session._enable_fallback is False,
        "inputs": [{"name": item.name, "type": item.type, "shape": item.shape}
                   for item in session.get_inputs()],
        "outputs": [{"name": item.name, "type": item.type, "shape": item.shape}
                    for item in session.get_outputs()],
    }
    return NiftiCpuSessionHandle(session, runtime, observed_runtime, intent.sha256,
                                 scientific._json_digest(observed_prepare),
                                 dict(pinned.ASSET), model_sha256, test_injected,
                                 ort.ExecutionMode.ORT_SEQUENTIAL, _HANDLE_QUALIFIED,
                                 directory, identity)


def release_staged_model(handle):
    """Remove only the fixed model file in the directory this factory created."""
    if (type(handle) is not NiftiCpuSessionHandle or handle._qualification is not _HANDLE_QUALIFIED
            or not isinstance(handle.staging_directory, Path)
            or type(handle.staging_identity) is not tuple):
        raise ValueError("factory-owned staging handle required")
    _cleanup_owned_staging(handle.staging_directory, handle.staging_identity)


def production_facade(handle, intent, expected_prepare):
    """Reject unqualified or injected handles before any model forward."""
    nifti.require_sealed_intent(intent, real=True)
    if (type(handle) is not NiftiCpuSessionHandle or handle._qualification is not _HANDLE_QUALIFIED
            or handle.test_injected is not False or type(intent) is not nifti.NiftiSourceIntent
            or handle.intent_sha256 != intent.sha256
            or handle.prepare_sha256 != scientific._json_digest(expected_prepare)
            or handle.asset != pinned.ASSET
            or handle.staged_model_sha256 != pinned.ASSET["onnx_sha256"]
            or handle.runtime != pinned.runtime_contract(testing=False)):
        raise ValueError("factory-qualified production NIfTI CPU handle required")
    options = handle.session.get_session_options()
    observed = handle.observed_runtime
    if (type(options.intra_op_num_threads) is not int or options.intra_op_num_threads != 1
            or type(options.inter_op_num_threads) is not int or options.inter_op_num_threads != 1
            or handle.sequential_mode is None or options.execution_mode != handle.sequential_mode
            or getattr(handle.session, "_enable_fallback", None) is not False
            or observed.get("onnxruntime") != control.ORT_VERSION
            or observed.get("providers") != ["CPUExecutionProvider"]
            or observed.get("intra_op_num_threads") != 1
            or observed.get("inter_op_num_threads") != 1
            or observed.get("execution_mode") != "ORT_SEQUENTIAL"
            or observed.get("fallback_disabled") is not True):
        raise ValueError("production NIfTI CPU runtime observation changed")
    return pinned.SessionFacade(pinned.RealSessionHandle(
        handle.session, handle.runtime, pinned._REAL_FACTORY_QUALIFIED))
