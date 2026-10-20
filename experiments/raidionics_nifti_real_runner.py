"""Research-only NIfTI CPU capability for a future explicitly authorized run.

The public entry has no injection path. The separate test protocol exercises
three monitored workers with synthetic assets and a mock ORT module only.
Neither entry is patient-level or product admission evidence.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).absolute().parents[1]))
from experiments import raidionics_case_runner as pinned
from experiments import raidionics_cpu_patch_probe as control
from experiments import raidionics_nifti_case_runner as scientific
from experiments import raidionics_nifti_cpu_adapter as adapter
from experiments import raidionics_nifti_cpu_runner as common
from experiments import raidionics_nifti_intent as nifti

VERSION = "research-nifti-real-cpu-capability-v1"
REAL_SUCCESS = "accepted_research_real_cpu_technical_candidate_only"
TEST_SUCCESS = "accepted_cpu_contract_test_only"
REAL_MODE = "real-cpu"
TEST_MODE = "cpu-contract-test"
_GO_QUALIFIED = object()
_ACTIVE_WORKER_GO = None


def _contract(mode):
    if mode not in (REAL_MODE, TEST_MODE):
        raise ValueError("unknown NIfTI CPU capability mode")
    return {"version": VERSION, "mode": mode, "asset": pinned.ASSET,
            "preprocessing": pinned.CONFIG, "ort_version": control.ORT_VERSION,
            "provider": "CPUExecutionProvider", "intra_op_num_threads": 1,
            "inter_op_num_threads": 1, "execution_mode": "ORT_SEQUENTIAL",
            "fallback_disabled": True, "test_injected": mode == TEST_MODE}


def _contract_sha256(mode):
    return scientific._json_digest(_contract(mode))


def _code_hashes():
    root = Path(__file__).absolute().parents[1]
    paths = ("experiments/raidionics_nifti_real_runner.py",
             "experiments/raidionics_nifti_cpu_adapter.py",
             "experiments/raidionics_nifti_cpu_runner.py",
             "experiments/raidionics_nifti_case_runner.py",
             "experiments/raidionics_nifti_intent.py",
             "experiments/raidionics_case_runner.py",
             "experiments/raidionics_pipeline_probe.py",
             "experiments/raidionics_geometry_probe.py",
             "experiments/raidionics_cpu_patch_probe.py")
    return {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in paths}


def _check_runtime(result, mode):
    runtime = result.get("runtime")
    if type(runtime) is not dict or set(runtime) != {
            "kind", "test_injected", "contract", "observed", "real_session_count",
            "real_forward_count", "simulated_session_count", "simulated_patch_count"}:
        raise ValueError("CPU runtime receipt schema differs")
    test = mode == TEST_MODE
    if (runtime["kind"] != mode or runtime["test_injected"] is not test
            or runtime["contract"] != pinned.runtime_contract(testing=test)
            or runtime["contract"].get("test_injected_ort") is not test
            or any(type(runtime[key]) is not int for key in (
                "real_session_count", "real_forward_count", "simulated_session_count", "simulated_patch_count"))
            or runtime["real_session_count"] != (0 if test else 1)
            or runtime["real_forward_count"] != (0 if test else result["patch_count"])
            or runtime["simulated_session_count"] != (1 if test else 0)
            or runtime["simulated_patch_count"] != (result["patch_count"] if test else 0)):
        raise ValueError("real and injected CPU counts or contract differ")
    observed = runtime["observed"]
    if (type(observed) is not dict or set(observed) != {
            "onnxruntime", "providers", "intra_op_num_threads", "inter_op_num_threads",
            "execution_mode", "fallback_disabled", "inputs", "outputs"}
            or observed["onnxruntime"] != control.ORT_VERSION
            or observed["providers"] != ["CPUExecutionProvider"]
            or type(observed["intra_op_num_threads"]) is not int
            or type(observed["inter_op_num_threads"]) is not int
            or observed["intra_op_num_threads"] != 1 or observed["inter_op_num_threads"] != 1
            or observed["execution_mode"] != "ORT_SEQUENTIAL"
            or observed["fallback_disabled"] is not True):
        raise ValueError("CPU runtime observation differs")
    inputs, outputs = observed["inputs"], observed["outputs"]
    if (type(inputs) is not list or len(inputs) != 1 or type(inputs[0]) is not dict
            or set(inputs[0]) != {"name", "type", "shape"}
            or inputs[0]["name"] != "input" or inputs[0]["type"] != "tensor(float)"
            or not pinned.metadata_shape(inputs[0]["shape"], control.INPUT_SHAPE)
            or type(outputs) is not list or len(outputs) != 4):
        raise ValueError("CPU input or output metadata differs")
    for item, name, size in zip(outputs,
            ("conv3d_36", "conv3d_35", "conv3d_34", "conv3d_33"), (160, 80, 40, 20), strict=True):
        if (type(item) is not dict or set(item) != {"name", "type", "shape"}
                or item["name"] != name or item["type"] != "tensor(float)"
                or not pinned.metadata_shape(item["shape"], (1, size, size, size, 2))):
            raise ValueError("CPU output metadata differs")


def _check_candidate_result(result, mode):
    if (type(result) is not dict or set(result) != {"preparation", "model_asset", "runtime",
            "staged_model_sha256", "patch_count", "candidate_bytes_sha256", "mask_sha256", "mask_nbytes",
            "shape_ijk", "affine_ras", "labels"}
            or type(result["preparation"]) is not dict
            or result["model_asset"] != pinned.ASSET
            or type(result["staged_model_sha256"]) is not str
            or not re.fullmatch("[0-9a-f]{64}", result["staged_model_sha256"])
            or (result["staged_model_sha256"] == pinned.ASSET["onnx_sha256"]) != (mode == REAL_MODE)
            or type(result["patch_count"]) is not int or result["patch_count"] < 1
            or result["labels"] != [0, 1]):
        raise ValueError("CPU candidate receipt contract differs")
    _check_runtime(result, mode)


def _check_receipt(receipt, job, job_sha, pid, *, prior=None):
    mode = job["runtime"]
    if (mode not in (REAL_MODE, TEST_MODE) or type(receipt) is not dict
            or set(receipt) != {"version", "stage", "nonce", "worker_pid", "worker_pgid",
                                "job_sha256", "intent_sha256", "contract_sha256", "result"}
            or receipt["version"] != VERSION or receipt["stage"] != job["stage"]
            or receipt["nonce"] != job["nonce"] or receipt["worker_pid"] != pid
            or receipt["worker_pgid"] != pid or receipt["job_sha256"] != job_sha
            or receipt["intent_sha256"] != job["intent_sha256"]
            or receipt["contract_sha256"] != _contract_sha256(mode)):
        raise ValueError("CPU worker receipt identity differs")
    if job["stage"] == "prepare":
        if type(receipt["result"]) is not dict or "binding" not in receipt["result"]:
            raise ValueError("CPU prepare receipt missing source binding")
        return
    if prior is None:
        raise ValueError("prior CPU receipt required")
    result = receipt["result"]
    _check_candidate_result(result, mode)
    if job["stage"] == "compute" and result["preparation"] != prior["result"]:
        raise ValueError("CPU compute preparation differs")
    if job["stage"] == "verify" and result != prior["result"]:
        raise ValueError("CPU verify receipt differs")


def _run_candidate(intent, output, expected_prepare, model_dir, *, test_hook=None):
    if type(intent) is not nifti.NiftiSourceIntent or type(expected_prepare) is not dict:
        raise ValueError("NIfTI source and prepare receipt required")
    nifti.require_sealed_intent(intent, real=test_hook is None)
    mode = TEST_MODE if test_hook is not None else REAL_MODE
    go = _ACTIVE_WORKER_GO
    if (type(go) is not tuple or len(go) != 5 or go[0] != intent.sha256
            or go[1] != "compute" or go[2] != mode
            or type(go[3]) is not str or not re.fullmatch("[0-9a-f]{32}", go[3])
            or go[4] is not _GO_QUALIFIED):
        raise ValueError("matching monitored compute GO required before source read")
    prepared = scientific._prepare(intent)
    preparation = scientific._prepare_claim(prepared)
    if preparation != expected_prepare:
        raise ValueError("fresh NIfTI compute preparation differs before staging")
    context = adapter.NiftiComputeContext(intent.sha256,
        scientific._json_digest(preparation), adapter._COMPUTE_QUALIFIED)
    adapter._ACTIVE_COMPUTE_CONTEXT = context
    handle = None
    try:
        if test_hook is None:
            handle = adapter.create_nifti_cpu_session(intent, preparation, context, model_dir)
            facade = adapter.production_facade(handle, intent, preparation)
            mode = REAL_MODE
        else:
            ort, stage = test_hook()
            handle = adapter.create_nifti_cpu_session(
                intent, preparation, context, model_dir, ort_module=ort, stage_model=stage)
            if handle.test_injected is not True:
                raise ValueError("test CPU hook requires injected handle")
            facade = pinned.SessionFacade(pinned.RealSessionHandle(
                handle.session, handle.runtime, pinned._REAL_FACTORY_QUALIFIED))
            mode = TEST_MODE
        written = common._candidate_from_prepared(intent, output, prepared, facade)
        if mode == REAL_MODE:
            adapter.production_facade(handle, intent, preparation)
        count = written["patch_count"]
        runtime = {"kind": mode, "test_injected": handle.test_injected,
                   "contract": handle.runtime, "observed": handle.observed_runtime,
                   "real_session_count": 0 if mode == TEST_MODE else 1,
                   "real_forward_count": 0 if mode == TEST_MODE else count,
                   "simulated_session_count": 1 if mode == TEST_MODE else 0,
                   "simulated_patch_count": count if mode == TEST_MODE else 0}
        result = {"preparation": preparation, "model_asset": handle.asset,
                  "staged_model_sha256": handle.staged_model_sha256,
                  "runtime": runtime, **written}
        _check_candidate_result(result, mode)
        return result
    finally:
        adapter._ACTIVE_COMPUTE_CONTEXT = None
        if handle is not None:
            adapter.release_staged_model(handle)


def _verify_candidate(intent, output, expected, preparation):
    mode = expected.get("runtime", {}).get("kind")
    if mode not in (REAL_MODE, TEST_MODE):
        raise ValueError("CPU verify mode differs")
    _check_candidate_result(expected, mode)
    if scientific._prepare_claim(scientific._prepare(intent)) != preparation:
        raise ValueError("CPU verify fresh preparation differs")
    if expected["preparation"] != preparation:
        raise ValueError("CPU verify preparation differs from compute")
    common._verify_candidate_file(intent, output, expected)
    return dict(expected)


def _cleanup_staged_copy(root):
    """After worker-group exit, remove only this run's fixed model copy."""
    root = pinned.safe_path(Path(root).absolute())
    if not root.is_dir():
        raise ValueError("owned run directory missing during staging cleanup")
    directory = pinned.safe_path(root / "staged-model")
    if not directory.exists():
        return {"status": "absent"}
    if not directory.is_dir():
        raise ValueError("staging path is not a directory")
    model = pinned.safe_path(directory / "model.onnx")
    entries = list(directory.iterdir())
    if entries == []:
        directory.rmdir()
        return {"status": "removed_empty"}
    if entries != [model] or not model.is_file():
        raise ValueError("unfamiliar staging contents; refusing cleanup")
    model.unlink()
    directory.rmdir()
    return {"status": "removed_model_copy"}


def _worker(job_path, *, test_hook=None):
    job_path = Path(job_path).absolute()
    root = job_path.parent
    try:
        job = common._read_json(job_path)
        stage, nonce, mode = job["stage"], job["nonce"], job["runtime"]
        if (stage not in common.STAGES or job_path.name != f"{stage}-job.json"
                or type(nonce) is not str or not re.fullmatch("[0-9a-f]{32}", nonce)
                or (mode == REAL_MODE and test_hook is not None)
                or (mode == TEST_MODE and not callable(test_hook))
                or mode not in (REAL_MODE, TEST_MODE)):
            return 2
        ready = {"nonce": nonce, "pid": os.getpid(), "pgid": os.getpgrp(), "stage": stage}
        common._write_json(root / f"{stage}-ready.json", ready)
        if sys.stdin.readline() != f"GO {nonce}\n":
            raise ValueError("nonce-bound GO required")
        raw = sys.stdin.readline(65537)
        if len(raw) > 65536 or not raw.endswith("\n"):
            raise ValueError("bounded NIfTI intent after GO required")
        intent = nifti.NiftiSourceIntent(raw[:-1].encode())
        if (set(job) != {"version", "stage", "nonce", "python", "intent_sha256",
                         "code_sha256", "contract_sha256", "runtime", "previous", "prior_pid"}
                or job["version"] != VERSION or job["python"] != sys.executable
                or job["intent_sha256"] != intent.sha256 or job["code_sha256"] != _code_hashes()
                or job["contract_sha256"] != _contract_sha256(mode)
                or any(os.environ.get(k) != v for k, v in pinned.THREAD_ENV.items())):
            raise ValueError("CPU worker job contract changed")
        common._write_json(root / f"{stage}-started.json", ready)
        if stage == "prepare":
            if job["previous"] is not None or job["prior_pid"] is not None:
                raise ValueError("CPU prepare prior stage invalid")
            result = scientific._prepare_claim(scientific._prepare(intent))
        else:
            if type(job["prior_pid"]) is not int or job["prior_pid"] == os.getpid():
                raise ValueError("CPU worker must use new process")
            previous_stage = "prepare" if stage == "compute" else "compute"
            previous_path = root / f"{previous_stage}-result.json"
            previous = common._read_json(previous_path)
            if common._file_sha256(previous_path) != job["previous"]:
                raise ValueError("previous CPU receipt bytes changed")
            previous_job_path = root / f"{previous_stage}-job.json"
            previous_job = common._read_json(previous_job_path)
            prior = common._read_json(root / "prepare-result.json") if previous_stage == "compute" else None
            _check_receipt(previous, previous_job, common._file_sha256(previous_job_path),
                           job["prior_pid"], prior=prior)
            if previous_job["intent_sha256"] != intent.sha256 or previous_job["runtime"] != mode:
                raise ValueError("previous CPU intent or runtime differs")
            if stage == "compute":
                global _ACTIVE_WORKER_GO
                _ACTIVE_WORKER_GO = (intent.sha256, stage, mode, nonce, _GO_QUALIFIED)
                result = _run_candidate(intent, root / "candidate", previous["result"],
                                        root / "staged-model", test_hook=test_hook)
            else:
                result = _verify_candidate(intent, root / "candidate", previous["result"],
                                           prior["result"] if prior else None)
        receipt = {"version": VERSION, "stage": stage, "nonce": nonce,
                   "worker_pid": os.getpid(), "worker_pgid": os.getpgrp(),
                   "job_sha256": common._file_sha256(job_path), "intent_sha256": intent.sha256,
                   "contract_sha256": _contract_sha256(mode), "result": result}
        common._write_json(root / f"{stage}-result.json", receipt)
        return 0
    except Exception as error:
        try:
            common._write_json(root / f"{job_path.stem.removesuffix('-job')}-failure.json",
                               {"error_type": type(error).__name__})
        except OSError:
            pass
        return 2
    finally:
        _ACTIVE_WORKER_GO = None


def _supervise(intent, run_dir, *, python, mode, timeout, rss_limit, interval,
               sampler, command_factory):
    if (type(intent) is not nifti.NiftiSourceIntent or mode not in (REAL_MODE, TEST_MODE)
            or (mode == REAL_MODE and command_factory is not None)):
        raise ValueError("invalid NIfTI CPU mode or worker command")
    nifti.require_sealed_intent(intent, real=mode == REAL_MODE)
    if control.absolute_python(python) != sys.executable:
        raise ValueError("NIfTI CPU runtime requires the current Python executable")
    success = REAL_SUCCESS if mode == REAL_MODE else TEST_SUCCESS
    return common._supervise_protocol(intent=intent, run_dir=run_dir, python=python,
        timeout=timeout, rss_limit=rss_limit, interval=interval, sampler=sampler,
        command_factory=command_factory, version=VERSION, success=success,
        contract_sha256=_contract_sha256(mode), runtime=mode, code_hashes=_code_hashes,
        scope="research technical candidate; no diagnosis or product admission",
        worker_script=__file__, receipt_checker=_check_receipt,
        post_cleanup=_cleanup_staged_copy)


def supervise_real(*, intent, run_dir, python, timeout=900., rss_limit=16 * 1024**3,
                   interval=.5):
    """Real capability; caller authorization is separate from this API."""
    return _supervise(intent, run_dir, python=python, mode=REAL_MODE, timeout=timeout,
                      rss_limit=rss_limit, interval=interval, sampler=control.sample_rss,
                      command_factory=None)


def _supervise_contract_test(*, intent, run_dir, python, command_factory,
                             timeout=900., rss_limit=16 * 1024**3, interval=.5,
                             sampler=control.sample_rss):
    """Explicit synthetic protocol; never reports real session or forward counts."""
    if not callable(command_factory):
        raise ValueError("test worker command required")
    return _supervise(intent, run_dir, python=python, mode=TEST_MODE, timeout=timeout,
                      rss_limit=rss_limit, interval=interval, sampler=sampler,
                      command_factory=command_factory)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hidden-worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.hidden_worker is None:
        parser.error("no external case CLI")
    return _worker(args.hidden_worker)


if __name__ == "__main__":
    raise SystemExit(main())
