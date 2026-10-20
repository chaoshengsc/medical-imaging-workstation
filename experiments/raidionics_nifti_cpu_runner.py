"""Research-only NIfTI CPU *contract* exercise with a deterministic mock.

There is deliberately no ORT import, model staging, real session factory, or
external case CLI. This module is not permission to inspect a real case. The
mock gate is a Python process control, not an operating-system security boundary.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import resource
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).absolute().parents[1]))
from experiments import raidionics_case_runner as pinned
from experiments import raidionics_cpu_patch_probe as control
from experiments import raidionics_nifti_case_runner as scientific
from experiments import raidionics_nifti_intent as nifti

VERSION = "research-nifti-cpu-mock-contract-v1"
SUCCESS = "accepted_mock_contract_only"
STAGES = ("prepare", "compute", "verify")
MAX_REPORT_BYTES = 4 * 1024**2
THREAD_ENV = pinned.THREAD_ENV


class MockCpuRuntime(pinned.FakeSession):
    """Exact permitted runtime type; probabilities depend only on the patch."""
    kind = "fake"

    def run(self, outputs, feeds):
        if outputs != ["conv3d_36"] or set(feeds) != {"input"}:
            raise ValueError("mock patch call contract changed")
        return super().run(outputs, feeds)


def _mock_gate(runtime):
    # In particular, RealSessionHandle, a subclass, and a duck-typed ORT object
    # all fail here, before NIfTI source verification or voxel decoding.
    if type(runtime) is not MockCpuRuntime or runtime.kind != "fake":
        raise ValueError("exact mock CPU runtime required before source read")


def _digest_array(array):
    return hashlib.sha256(memoryview(array).cast("B")).hexdigest()


def _contract():
    return {"asset_expectation": pinned.ASSET, "preprocessing": pinned.CONFIG,
            "patch_input_shape": list(control.INPUT_SHAPE),
            "patch_output_shape": list(control.OUTPUT_SHAPE),
            "runtime": {"kind": "mock", "provider_metadata": "CPUExecutionProvider",
                        "real_runtime_options_verified": False},
            "future_real_runtime_requirements": {"intra_op_num_threads": 1,
                "inter_op_num_threads": 1, "execution_mode": "ORT_SEQUENTIAL",
                "fallback_disabled": True}}


def _contract_sha256():
    return scientific._json_digest(_contract())


def _preparation(prepared):
    import numpy as np

    resampled = prepared[4]
    if not np.allclose(resampled.header.get_zooms()[:3], (1., 1., 1.), rtol=0, atol=1e-6):
        raise ValueError("fixed 1mm resample contract changed")
    return {**scientific._prepare_claim(prepared), "contract_sha256": _contract_sha256()}


def run_mock_candidate(intent, output, *, runtime, expected_prepare=None):
    """Create one source-grid candidate; runtime rejection precedes source I/O."""
    _mock_gate(runtime)
    if not isinstance(intent, nifti.NiftiSourceIntent):
        raise ValueError("frozen NIfTI image intent required")
    prepared = scientific._prepare(intent)
    preparation = _preparation(prepared)
    if expected_prepare is not None and preparation != expected_prepare:
        raise ValueError("compute preparation differs before mock forward")
    facade = pinned.SessionFacade(runtime)
    written = _candidate_from_prepared(intent, output, prepared, facade)
    return {"preparation": preparation, "model_asset": pinned.ASSET,
            "runtime": {"kind": "mock", "exact_type": "MockCpuRuntime", "provider": "CPUExecutionProvider",
                        "real_session_count": 0, "real_forward_count": 0}, **written}


def _candidate_from_prepared(intent, output, prepared, facade):
    """Official patch/reconstruction and native-ijk RAS candidate writer."""
    import nibabel as nib
    import numpy as np

    functions, image, foreground, bbox, resampled, normalized, _, _ = prepared
    probabilities = functions["__run_predictions_patch"](
        normalized[None, ..., None], facade, scientific._parameters())
    if (probabilities.shape != resampled.shape + (2,)
            or not np.isfinite(probabilities).all()
            or probabilities.min() < 0 or probabilities.max() > 1):
        raise ValueError("two-class stitched probabilities invalid")
    channels = functions["reconstruct_post_predictions"](
        probabilities, scientific._parameters(), bbox, image, foreground, resampled)
    if (channels.shape != image.shape + (2,) or channels.dtype != np.uint8
            or not np.isin(channels, (0, 1)).all()):
        raise ValueError("source-grid two-class channels invalid")
    mask = np.ascontiguousarray(channels[..., 1])
    affine = np.asarray(intent.payload["geometry"]["affine_ras"], dtype=np.float64)
    if not np.array_equal(image.affine, affine):
        raise ValueError("source affine changed")
    output = Path(output)
    output.mkdir(mode=0o700, exist_ok=False)
    candidate = nib.Nifti1Image(mask, affine)
    candidate.header.set_xyzt_units("mm")
    candidate.header.set_slope_inter(1, 0)
    candidate.set_qform(affine, code=1)
    candidate.set_sform(affine, code=1)
    path = output / "candidate.nii"
    nib.save(candidate, path)
    return {"patch_count": facade.patch_count, "candidate_bytes_sha256": nifti._sha256_file(path)[0],
            "mask_sha256": _digest_array(mask), "mask_nbytes": int(mask.nbytes),
            "shape_ijk": list(mask.shape), "affine_ras": affine.tolist(),
            "labels": [0, 1]}


def verify_mock_candidate(intent, output, expected):
    """Fresh source/preprocessing and on-disk candidate read, in verify worker."""
    if not isinstance(intent, nifti.NiftiSourceIntent) or type(expected) is not dict:
        raise ValueError("frozen source and compute receipt required")
    prepared = scientific._prepare(intent)
    preparation = _preparation(prepared)
    expected_keys = {"preparation", "model_asset", "runtime", "patch_count",
                     "candidate_bytes_sha256", "mask_sha256", "mask_nbytes",
                     "shape_ijk", "affine_ras", "labels"}
    if (set(expected) != expected_keys or expected["preparation"] != preparation
            or expected["model_asset"] != pinned.ASSET
            or expected["runtime"] != {"kind": "mock", "exact_type": "MockCpuRuntime",
                  "provider": "CPUExecutionProvider", "real_session_count": 0, "real_forward_count": 0}
            or type(expected["patch_count"]) is not int or expected["patch_count"] < 1
            or expected["labels"] != [0, 1]):
        raise ValueError("compute receipt contract differs from current source/runtime")
    _verify_candidate_file(intent, output, expected)
    return dict(expected)


def _verify_candidate_file(intent, output, expected):
    """Independent on-disk binary mask and native RAS geometry check."""
    import nibabel as nib
    import numpy as np

    path = Path(output) / "candidate.nii"
    if (path.is_symlink() or not path.is_file() or path.stat().st_size > nifti.MAX_FILE_BYTES
            or nifti._sha256_file(path)[0] != expected["candidate_bytes_sha256"]):
        raise ValueError("candidate bytes changed or unbounded")
    image = nib.load(str(path), mmap=False)
    source_shape = tuple(intent.payload["geometry"]["shape_ijk"])
    affine = np.asarray(intent.payload["geometry"]["affine_ras"], dtype=np.float64)
    if (image.shape != source_shape or image.get_data_dtype() != np.dtype("uint8")
            or image.header.get_xyzt_units()[0] != "mm"
            or image.dataobj.slope != 1 or image.dataobj.inter != 0):
        raise ValueError("candidate source-grid storage differs")
    qform, qcode = image.get_qform(coded=True)
    sform, scode = image.get_sform(coded=True)
    if qcode != 1 or scode != 1:
        raise ValueError("candidate qform/sform codes differ")
    for form in (image.affine, qform, sform):
        if (form is None or not np.allclose(form, affine, atol=nifti.AFFINE_ATOL_MM, rtol=0)
                or nifti._corner_world_error(form, affine, source_shape) > nifti.WORLD_ATOL_MM):
            raise ValueError("candidate RAS source-grid corners differ")
    mask = np.ascontiguousarray(image.dataobj.get_unscaled())
    if (mask.dtype != np.uint8 or not np.isin(mask, (0, 1)).all()
            or expected["shape_ijk"] != list(mask.shape)
            or expected["affine_ras"] != affine.tolist()
            or expected["mask_nbytes"] != mask.nbytes
            or expected["mask_sha256"] != _digest_array(mask)):
        raise ValueError("candidate labels, voxels, or mask hash differ")


def _read_json(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_REPORT_BYTES:
        raise ValueError("bounded protocol JSON required")
    value = json.loads(path.read_bytes())
    if type(value) is not dict:
        raise ValueError("protocol object required")
    return value


def _write_json(path, value):
    with Path(path).open("xb") as stream:
        stream.write(nifti._json_bytes(value))


def _file_sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _code_hashes():
    root = Path(__file__).absolute().parents[1]
    paths = ("experiments/raidionics_nifti_cpu_runner.py", "experiments/raidionics_nifti_case_runner.py",
             "experiments/raidionics_nifti_intent.py", "experiments/raidionics_case_runner.py",
             "experiments/raidionics_pipeline_probe.py", "experiments/raidionics_geometry_probe.py",
             "experiments/raidionics_cpu_patch_probe.py")
    return {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in paths}


def _check_receipt(receipt, job, job_sha, pid, *, prior=None):
    if (type(receipt) is not dict or set(receipt) != {"version", "stage", "nonce", "worker_pid",
            "worker_pgid", "job_sha256", "intent_sha256", "contract_sha256", "result"}
            or receipt["version"] != VERSION or receipt["stage"] != job["stage"]
            or receipt["nonce"] != job["nonce"] or receipt["worker_pid"] != pid
            or receipt["worker_pgid"] != pid or receipt["job_sha256"] != job_sha
            or receipt["intent_sha256"] != job["intent_sha256"]
            or receipt["contract_sha256"] != job["contract_sha256"]
            or type(receipt["result"]) is not dict):
        raise ValueError("worker receipt identity or stage differs")
    if job["stage"] == "prepare":
        if receipt["result"].get("contract_sha256") != _contract_sha256():
            raise ValueError("prepare receipt contract differs")
    else:
        result = receipt["result"]
        if prior is None:
            raise ValueError("previous receipt required")
        if (result.get("model_asset") != pinned.ASSET
                or result.get("runtime") != {"kind": "mock", "exact_type": "MockCpuRuntime",
                    "provider": "CPUExecutionProvider", "real_session_count": 0, "real_forward_count": 0}
                or type(result.get("patch_count")) is not int or result["patch_count"] < 1
                or result.get("preparation", {}).get("contract_sha256") != _contract_sha256()):
            raise ValueError("candidate receipt contract differs")
        if job["stage"] == "compute" and result["preparation"] != prior["result"]:
            raise ValueError("compute preparation differs from prepare")
        if job["stage"] == "verify" and result != prior["result"]:
            raise ValueError("verify receipt differs from compute")


def _worker(job_path):
    job_path = Path(job_path).absolute()
    root = job_path.parent
    try:
        job = _read_json(job_path)
        stage, nonce = job["stage"], job["nonce"]
        if (stage not in STAGES or job_path.name != f"{stage}-job.json"
                or type(nonce) is not str or not re.fullmatch("[0-9a-f]{32}", nonce)):
            return 2
        ready = {"nonce": nonce, "pid": os.getpid(), "pgid": os.getpgrp(), "stage": stage}
        _write_json(root / f"{stage}-ready.json", ready)
        if sys.stdin.readline() != f"GO {nonce}\n":
            raise ValueError("nonce-bound GO required")
        raw = sys.stdin.readline(65537)
        if len(raw) > 65536 or not raw.endswith("\n"):
            raise ValueError("bounded frozen intent after GO required")
        intent = nifti.NiftiSourceIntent(raw[:-1].encode())
        if (set(job) != {"version", "stage", "nonce", "python", "intent_sha256", "code_sha256",
                         "contract_sha256", "runtime", "previous", "prior_pid"}
                or job["version"] != VERSION or job["python"] != sys.executable
                or job["intent_sha256"] != intent.sha256 or job["code_sha256"] != _code_hashes()
                or job["contract_sha256"] != _contract_sha256() or job["runtime"] != "mock"
                or any(os.environ.get(k) != v for k, v in THREAD_ENV.items())):
            raise ValueError("worker job contract changed")
        _write_json(root / f"{stage}-started.json", ready)
        if stage == "prepare":
            if job["previous"] is not None or job["prior_pid"] is not None:
                raise ValueError("prepare prior stage is invalid")
            result = _preparation(scientific._prepare(intent))
        else:
            if type(job["prior_pid"]) is not int or job["prior_pid"] == os.getpid():
                raise ValueError("worker must use a new process")
            previous_stage = "prepare" if stage == "compute" else "compute"
            previous_path = root / f"{previous_stage}-result.json"
            previous = _read_json(previous_path)
            if _file_sha256(previous_path) != job["previous"]:
                raise ValueError("previous receipt bytes changed")
            previous_job_path = root / f"{previous_stage}-job.json"
            previous_job = _read_json(previous_job_path)
            prior = _read_json(root / "prepare-result.json") if previous_stage == "compute" else None
            _check_receipt(previous, previous_job, _file_sha256(previous_job_path), job["prior_pid"], prior=prior)
            if previous_job["intent_sha256"] != intent.sha256:
                raise ValueError("previous source intent differs")
            if stage == "compute":
                result = run_mock_candidate(intent, root / "candidate", runtime=MockCpuRuntime(),
                                            expected_prepare=previous["result"])
            else:
                result = verify_mock_candidate(intent, root / "candidate", previous["result"])
        receipt = {"version": VERSION, "stage": stage, "nonce": nonce,
                   "worker_pid": os.getpid(), "worker_pgid": os.getpgrp(),
                   "job_sha256": _file_sha256(job_path), "intent_sha256": intent.sha256,
                   "contract_sha256": _contract_sha256(), "result": result}
        _write_json(root / f"{stage}-result.json", receipt)
        return 0
    except Exception as error:
        try:
            _write_json(root / f"{job_path.stem.removesuffix('-job')}-failure.json",
                        {"error_type": type(error).__name__})
        except OSError:
            pass
        return 2


def _stage(job, root, intent, python, deadline, rss_limit, interval, sampler, prior_pgids,
           command_factory, *, worker_script=None, receipt_checker=None, post_cleanup=None):
    receipt_checker = _check_receipt if receipt_checker is None else receipt_checker
    stage = job["stage"]
    path = root / f"{stage}-job.json"
    _write_json(path, job)
    job_sha = _file_sha256(path)
    summary = {"stage": stage, "status": "blocked", "go_sent": False,
               "post_go_rss_sample_count": 0}
    process = None
    cleanup = {"process_group_absent": True, "leader_reaped": True}
    next_sample = time.monotonic()
    try:
        command = (command_factory(stage, path) if command_factory else
                   [python, str(Path(worker_script or __file__).absolute()), "--hidden-worker", str(path)])
        env = dict(os.environ, **THREAD_ENV, PYTHONDONTWRITEBYTECODE="1", CUDA_VISIBLE_DEVICES="")
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, env=env, start_new_session=True, text=True,
            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE,
                                                 (nifti.MAX_FILE_BYTES, nifti.MAX_FILE_BYTES)))
        summary["pgid"] = process.pid
        if process.pid in prior_pgids or os.getpgid(process.pid) != process.pid or process.pid == os.getpgrp():
            raise ValueError("worker process group not fresh and isolated")
        while time.monotonic() < deadline:
            now = time.monotonic()
            if (summary["go_sent"] and not summary["post_go_rss_sample_count"]) or now >= next_sample:
                rss = sampler(process.pid, min(2., max(.001, deadline - now)))
                if type(rss) is not int or rss < 0:
                    raise ValueError("RSS monitor failed")
                measured = time.monotonic()
                summary["peak_sampled_group_rss_bytes"] = max(
                    summary.get("peak_sampled_group_rss_bytes", 0), rss)
                if summary["go_sent"]:
                    summary["post_go_rss_sample_count"] += 1
                if measured >= deadline or rss >= rss_limit:
                    summary["status"] = "time_out" if measured >= deadline else "resource_limited"
                    break
                next_sample = measured + interval
            if process.poll() is not None:
                summary["status"] = ("pending_receipt" if process.returncode == 0
                                     and summary["post_go_rss_sample_count"] else "runtime_failure")
                break
            ready_path = root / f"{stage}-ready.json"
            if not summary["go_sent"] and ready_path.exists():
                if _read_json(ready_path) != {"nonce": job["nonce"], "pid": process.pid,
                                               "pgid": process.pid, "stage": stage}:
                    raise ValueError("READY identity differs")
                process.stdin.write(f"GO {job['nonce']}\n{intent.canonical_json.decode()}\n")
                process.stdin.flush()
                summary["go_sent"] = True
                next_sample = time.monotonic()
            time.sleep(min(.01, max(0., deadline - time.monotonic())))
        else:
            summary["status"] = "time_out"
    except KeyboardInterrupt:
        summary["status"] = "cancelled"
    except Exception as error:
        summary.update(status="blocked", error=type(error).__name__)
    finally:
        if process is not None:
            with control.scoped_cancel_signals(ignore=True):
                try:
                    cleanup = control.cleanup_group(process, grace=.2)
                except OSError:
                    cleanup = {"process_group_absent": False, "leader_reaped": False}
            summary["exit_code"] = process.returncode
            if process.stdin:
                process.stdin.close()
        summary["cleanup"] = cleanup
    if not cleanup["process_group_absent"] or not cleanup["leader_reaped"]:
        summary["status"] = "blocked"
        if post_cleanup is not None and stage == "compute":
            summary["staging_cleanup"] = {"status": "skipped_unconfirmed_process_group"}
    elif post_cleanup is not None and stage == "compute":
        try:
            summary["staging_cleanup"] = post_cleanup(root)
        except Exception as error:
            summary.update(status="blocked", staging_cleanup={
                "status": "failed", "error": type(error).__name__})
    if summary["status"] == "pending_receipt":
        try:
            if _file_sha256(path) != job_sha:
                raise ValueError("job changed after dispatch")
            receipt = _read_json(root / f"{stage}-result.json")
            prior = None
            if stage != "prepare":
                previous_stage = "prepare" if stage == "compute" else "compute"
                previous_path = root / f"{previous_stage}-result.json"
                if _file_sha256(previous_path) != job["previous"]:
                    raise ValueError("previous receipt changed after dispatch")
                prior = _read_json(previous_path)
            receipt_checker(receipt, job, job_sha, process.pid, prior=prior)
            if stage == "verify":
                previous = _read_json(root / "compute-result.json")
                if (_file_sha256(root / "compute-result.json") != job["previous"]
                        or receipt["result"].get("preparation") != previous["result"].get("preparation")
                        or any(receipt["result"].get(k) != previous["result"].get(k)
                               for k in ("candidate_bytes_sha256", "mask_sha256", "mask_nbytes",
                                         "shape_ijk", "affine_ras", "labels", "model_asset", "runtime"))):
                    raise ValueError("independent verify result differs")
            summary.update(status="stage_accepted", receipt=receipt)
        except Exception:
            summary.update(status="runtime_failure", error="receipt rejected")
    if time.monotonic() >= deadline:
        summary["status"] = "time_out"
        summary.pop("receipt", None)
    return summary


def supervise_mock(*, intent, run_dir, python, runtime_type=MockCpuRuntime,
                   timeout=900., rss_limit=16 * 1024**3, interval=.5,
                   sampler=control.sample_rss, command_factory=None):
    """Fresh prepare, mock compute and independent verify; no real runtime path."""
    if runtime_type is not MockCpuRuntime:
        raise ValueError("only exact mock runtime factory permitted before source read")
    nifti.require_sealed_intent(intent)
    return _supervise_protocol(intent=intent, run_dir=run_dir, python=python,
        timeout=timeout, rss_limit=rss_limit, interval=interval, sampler=sampler,
        command_factory=command_factory, version=VERSION, success=SUCCESS,
        contract_sha256=_contract_sha256(), runtime="mock", code_hashes=_code_hashes,
        scope="research mock contract validation; no real model inference or product admission")


def _supervise_protocol(*, intent, run_dir, python, timeout, rss_limit, interval,
                        sampler, command_factory, version, success, contract_sha256,
                        runtime, code_hashes, scope, worker_script=None, receipt_checker=None,
                        post_cleanup=None):
    """Shared three-stage process, monitor, GO, receipt and cleanup mechanics."""
    if (not isinstance(intent, nifti.NiftiSourceIntent) or os.name != "posix"
            or type(timeout) not in (int, float) or not 0 < timeout <= 900
            or type(rss_limit) is not int or not 0 < rss_limit <= 16 * 1024**3
            or type(interval) not in (int, float) or not 0 < interval <= .5):
        raise ValueError("invalid intent or expanded supervision budget")
    python = control.absolute_python(python)
    root = control.approved_run_dir(run_dir, root=control.ARTIFACT_ROOT)
    root.mkdir(mode=0o700)
    start = time.monotonic()
    deadline = start + timeout
    summary = {"version": version, "status": "blocked", "attempt_count": 1, "stages": [],
               "intent_sha256": intent.sha256, "contract_sha256": contract_sha256,
               "runtime": runtime, "timeout_seconds": timeout,
               "rss_stop_line_bytes": rss_limit, "sample_interval_seconds": interval,
               "rss_is_sampled_not_hard_cap": True, "scope": scope}
    previous = None
    prior_pgids = []
    with control.scoped_cancel_signals():
        try:
            for stage in STAGES:
                job = {"version": version, "stage": stage, "nonce": uuid.uuid4().hex,
                       "python": python, "intent_sha256": intent.sha256,
                       "code_sha256": code_hashes(), "contract_sha256": contract_sha256,
                       "runtime": runtime, "previous": _file_sha256(root / f"{previous['stage']}-result.json") if previous else None,
                       "prior_pid": prior_pgids[-1] if previous else None}
                result = _stage(job, root, intent, python, deadline, rss_limit, interval,
                                sampler, prior_pgids, command_factory,
                                worker_script=worker_script, receipt_checker=receipt_checker,
                                post_cleanup=post_cleanup)
                summary["stages"].append(result)
                if result["status"] != "stage_accepted":
                    summary["status"] = result["status"]
                    break
                prior_pgids.append(result["pgid"])
                previous = result["receipt"]
            else:
                summary["status"] = success
        except KeyboardInterrupt:
            summary["status"] = "cancelled"
        except Exception as error:
            summary.update(status="blocked", error=type(error).__name__)
    if time.monotonic() >= deadline:
        summary["status"] = "time_out"
    summary["wall_seconds"] = time.monotonic() - start
    summary["overall_accepted"] = summary["status"] == success
    _write_json(root / "supervisor.json", summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hidden-worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.hidden_worker is None:
        parser.error("no external case CLI")
    return _worker(args.hidden_worker)


if __name__ == "__main__":
    raise SystemExit(main())
