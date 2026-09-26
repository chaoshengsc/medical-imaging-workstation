"""One supervised, research-only CPU forward on a deterministic synthetic patch.

The hidden worker requires a nonce-bound GO on stdin before importing numpy/ORT,
reading the fixed ZIP, or constructing a session. This is a process control, not
an OS security boundary. RSS is sampled, not a hard memory cap. No retry occurs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import re
import signal
import stat
import subprocess
import sys
import time
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path

ZIP_SIZE = 68913186
ZIP_SHA256 = "62120ab8f8c9dc86bd14374b2aa33116d4fe828d16dd73d968c39b9023937ceb"
MODEL_SIZE = 74632448
MODEL_SHA256 = "b74764e90722b1071dab8b085be0d916f8f318d5bed987470fe15198febb81c8"
MODEL_MEMBER = "MRI_Meningioma/model.onnx"
INPUT_SHAPE = (1, 160, 160, 160, 1)
OUTPUT_SHAPE = (1, 160, 160, 160, 2)
INPUT_SHA256 = "a69fc7b4bdaecca601647b22600d23b7a80b91a6329ee21cfc2ba8c09a113765"
ORT_VERSION = "1.23.2"
TIMEOUT_SECONDS = 900.0
RSS_LIMIT_BYTES = 16 * 1024**3
SAMPLE_INTERVAL_SECONDS = 0.5
ARTIFACT_ROOT = (
    Path(__file__).absolute().parents[1]
    / "Annotation_Projects/research_model_artifacts/raidionics-meningioma-v12-95775129"
)
FIXED_ZIP = ARTIFACT_ROOT / "Raidionics-MRI_Meningioma-ONNX-v12.zip"
SUCCESS = "succeeded_patch_technical_only"


@contextmanager
def scoped_cancel_signals(*, ignore=False):
    """Only this CLI process; restore handlers, including after cancellation."""
    signals = (
        (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
        if ignore
        else (signal.SIGTERM, signal.SIGHUP)
    )
    previous = {sig: signal.getsignal(sig) for sig in signals}

    def cancelled(signum, frame):
        raise KeyboardInterrupt(f"cancelled by signal {signum}")

    try:
        for sig in signals:
            signal.signal(sig, signal.SIG_IGN if ignore else cancelled)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def absolute_python(value) -> str:
    # Resolving conda's executable symlink can select a different environment.
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError("--python must be absolute")
    return str(path.absolute())


def approved_run_dir(value, root=ARTIFACT_ROOT) -> Path:
    """Canonical ignored parent, a fresh name, and no symlink traversal."""
    path = Path(value).absolute()
    root = Path(root).resolve()
    parent = path.parent.resolve()
    if not parent.is_relative_to(root) or not parent.is_dir():
        raise ValueError("run directory parent must exist under research artifact root")
    if path.exists() or path.is_symlink():
        raise ValueError("run directory must be fresh and cannot be a symlink")
    for component in (path.parent, *path.parent.parents):
        if component.is_symlink():
            raise ValueError("run directory cannot traverse a parent symlink")
        if component == root:
            break
    return parent / path.name


def write_json_new(path: Path, payload: dict) -> None:
    with path.open("x") as stream:
        json.dump(payload, stream, indent=2, allow_nan=False)
        stream.write("\n")


def read_small_json(path: Path) -> dict:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 64 * 1024:
        raise ValueError("missing, oversized, or symlink JSON result")
    result = json.loads(path.read_text())
    if not isinstance(result, dict):
        raise ValueError("JSON result must be an object")
    return result


def digest_file(path: Path, expected_size: int, expected_hash: str) -> None:
    if not path.is_file() or path.stat().st_size != expected_size:
        raise ValueError("asset size mismatch")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    if digest.hexdigest() != expected_hash:
        raise ValueError("asset SHA256 mismatch")


def stage_model(zip_path: Path, run_dir: Path) -> Path:
    """Stream only the exact safe member, never extractall or other assets."""
    digest_file(zip_path, ZIP_SIZE, ZIP_SHA256)
    model = run_dir / "model.onnx"
    with zipfile.ZipFile(zip_path) as archive:
        members = [info for info in archive.infolist() if info.filename == MODEL_MEMBER]
        if len(members) != 1:
            raise ValueError("model member missing or duplicated")
        info = members[0]
        mode = info.external_attr >> 16
        if (
            info.is_dir()
            or stat.S_ISLNK(mode)
            or info.flag_bits & 1
            or info.file_size != MODEL_SIZE
        ):
            raise ValueError("unsafe or incorrect model member")
        digest = hashlib.sha256()
        size = 0
        with archive.open(info) as source, model.open("xb") as target:
            while block := source.read(1024 * 1024):
                size += len(block)
                if size > MODEL_SIZE:
                    raise ValueError("model member exceeds fixed size")
                digest.update(block)
                target.write(block)
        if size != MODEL_SIZE or digest.hexdigest() != MODEL_SHA256:
            raise ValueError("extracted model hash/size mismatch")
    # Verify the file the session will actually open, before constructing it.
    digest_file(model, MODEL_SIZE, MODEL_SHA256)
    return model


def synthetic_input():
    import numpy as np

    axis = np.arange(160, dtype=np.int32)
    values = (axis[:, None, None] + 2 * axis[None, :, None] + 3 * axis[None, None, :]) % 256
    tensor = np.ascontiguousarray((values.astype(np.float32) / np.float32(256))[None, ..., None])
    if tensor.shape != INPUT_SHAPE or tensor.dtype != np.float32 or not tensor.flags.c_contiguous:
        raise ValueError("synthetic input contract mismatch")
    digest = hashlib.sha256(tensor.tobytes(order="C")).hexdigest()
    if digest != INPUT_SHA256 or float(tensor.max()) == float(tensor.min()):
        raise ValueError("synthetic input hash or nonconstant contract mismatch")
    return tensor


def validate_probabilities(output, *, expected_shape=OUTPUT_SHAPE) -> dict:
    import numpy as np

    if (
        not isinstance(output, np.ndarray)
        or output.shape != expected_shape
        or output.dtype != np.float32
    ):
        raise ValueError("output FLOAT shape/dtype mismatch")
    if not np.isfinite(output).all():
        raise ValueError("output contains nonfinite probabilities")
    minimum, maximum = float(output.min()), float(output.max())
    sum_error = float(np.max(np.abs(output.sum(axis=-1) - np.float32(1))))
    if minimum < -1e-6 or maximum > 1 + 1e-6 or sum_error > 1e-5:
        raise ValueError("output probability range/channel sum mismatch")
    return {
        "name": "conv3d_36",
        "shape": list(output.shape),
        "dtype": "float32",
        "sha256": hashlib.sha256(output.tobytes(order="C")).hexdigest(),
        "element_count": int(output.size),
        "all_finite": True,
        "minimum": minimum,
        "maximum": maximum,
        "max_channel_sum_error": sum_error,
    }


def metadata_shape_matches(shape, actual_shape) -> bool:
    return (
        isinstance(shape, (list, tuple))
        and len(shape) == len(actual_shape)
        and (shape[0] == 1 or shape[0] is None or isinstance(shape[0], str))
        and list(shape[1:]) == list(actual_shape[1:])
    )


def worker(job_path: Path) -> int:
    """No third-party imports, asset reads, or session until a guarded GO."""
    start = time.monotonic()
    job = read_small_json(job_path)
    run_dir = job_path.parent
    nonce = job["nonce"]
    result = {
        "status": "blocked",
        "nonce": nonce,
        "worker_pid": os.getpid(),
        "worker_pgid": os.getpgrp(),
        "python_path": sys.executable,
        "platform_machine": platform.machine(),
    }
    write_json_new(
        run_dir / "ready.json", {"nonce": nonce, "pid": os.getpid(), "pgid": os.getpgrp()}
    )
    message = ""
    try:
        message = sys.stdin.readline()
        if message != f"GO {nonce}\n":
            raise ValueError("missing nonce-bound supervised GO")
        if (
            job.get("protocol") != 1
            or Path(job["zip"]) != FIXED_ZIP
            or job["input_sha256"] != INPUT_SHA256
        ):
            raise ValueError("fixed worker job contract mismatch")
        # The only actual runtime import and session/forward are below this gate.
        import numpy as np
        import onnxruntime as ort

        if ort.__version__ != ORT_VERSION:
            raise ValueError("ORT version changed from approved 1.23.2")
        result["versions"] = {"numpy": np.__version__, "onnxruntime": ort.__version__}
        write_json_new(
            run_dir / "phase-staging.json", {"nonce": nonce, "pid": os.getpid(), "phase": "staging"}
        )
        model = stage_model(Path(job["zip"]), run_dir)
        result.update(
            zip_sha256=ZIP_SHA256,
            zip_size=ZIP_SIZE,
            model_sha256=MODEL_SHA256,
            model_size=MODEL_SIZE,
            official_published_zip_digest=None,
        )
        tensor = synthetic_input()
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        write_json_new(
            run_dir / "phase-session-starting.json",
            {"nonce": nonce, "pid": os.getpid(), "phase": "session_starting"},
        )
        session_start = time.monotonic()
        session = ort.InferenceSession(
            str(model), sess_options=options, providers=["CPUExecutionProvider"]
        )
        result["session_seconds"] = time.monotonic() - session_start
        session.disable_fallback()
        providers = session.get_providers()
        if providers != ["CPUExecutionProvider"]:
            raise ValueError("CPU-only provider contract mismatch")
        inputs = session.get_inputs()
        outputs = session.get_outputs()
        if (
            len(inputs) != 1
            or inputs[0].name != "input"
            or not metadata_shape_matches(inputs[0].shape, INPUT_SHAPE)
            or inputs[0].type != "tensor(float)"
        ):
            raise ValueError("model input metadata mismatch")
        selected = [item for item in outputs if item.name == "conv3d_36"]
        if (
            len(selected) != 1
            or not metadata_shape_matches(selected[0].shape, OUTPUT_SHAPE)
            or selected[0].type != "tensor(float)"
        ):
            raise ValueError("model selected output metadata mismatch")
        result.update(
            providers=providers,
            input={
                "name": "input",
                "shape": list(tensor.shape),
                "dtype": "float32",
                "c_contiguous": True,
                "sha256": INPUT_SHA256,
            },
            output_metadata=[
                {"name": item.name, "shape": item.shape, "type": item.type} for item in outputs
            ],
            session_options={
                "intra_op_num_threads": 1,
                "inter_op_num_threads": 1,
                "execution_mode": "ORT_SEQUENTIAL",
            },
        )
        write_json_new(
            run_dir / "phase-forward-starting.json",
            {"nonce": nonce, "pid": os.getpid(), "phase": "forward_starting"},
        )
        forward_start = time.monotonic()
        # Exactly one forward, one requested output, no warmup or retry.
        predicted = session.run(["conv3d_36"], {"input": tensor})
        result["forward_seconds"] = time.monotonic() - forward_start
        write_json_new(
            run_dir / "phase-validation-starting.json",
            {"nonce": nonce, "pid": os.getpid(), "phase": "validation_starting"},
        )
        validation_start = time.monotonic()
        if len(predicted) != 1:
            raise ValueError("session returned incorrect output count")
        result["output"] = validate_probabilities(predicted[0])
        if session.get_providers() != providers:
            raise ValueError("provider changed during forward")
        result["validation_seconds"] = time.monotonic() - validation_start
        result.update(
            status=SUCCESS,
            forward_count=1,
            requested_outputs=["conv3d_36"],
            worker_full_wall_seconds=time.monotonic() - start,
        )
        code = 0
    except Exception as error:
        result.update(
            status="runtime_failure" if message == f"GO {nonce}\n" else "blocked",
            error=f"{type(error).__name__}: {error}",
            worker_full_wall_seconds=time.monotonic() - start,
        )
        code = 2
    write_json_new(run_dir / "result.json", result)
    return code


def parse_rss(ps_output: str, pgid: int) -> int:
    total = 0
    found = False
    leader_found = False
    if not ps_output.strip():
        raise RuntimeError("RSS monitor returned an empty sample")
    for line in ps_output.splitlines():
        columns = line.split()
        if len(columns) != 3:
            raise RuntimeError("RSS monitor returned a malformed row")
        try:
            pid, group, kib = map(int, columns)
        except ValueError as error:
            raise RuntimeError("RSS monitor returned a noninteger row") from error
        if pid < 0 or group < 0 or kib < 0:
            raise RuntimeError("RSS monitor returned invalid pgid/RSS")
        if group == pgid:
            found = True
            leader_found = leader_found or pid == pgid
            total += kib
    if not found or not leader_found:
        raise RuntimeError("worker group/leader absent from RSS sample")
    return total * 1024


def sample_rss(pgid: int, timeout: float) -> int:
    sample = subprocess.run(
        ["/bin/ps", "-axo", "pid=,pgid=,rss="],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        timeout=timeout,
    )
    return parse_rss(sample.stdout, pgid)


def group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def cleanup_group(process: subprocess.Popen, *, grace=1.0) -> dict:
    """Clean descendants even when the leader has already exited successfully."""
    pgid = process.pid
    began = time.monotonic()
    for sig, allowance in ((signal.SIGTERM, grace), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + allowance
        while time.monotonic() < deadline:
            process.poll()  # Reap the leader, including a just-terminated leader.
            if not group_exists(pgid):
                break
            time.sleep(0.02)
        if not group_exists(pgid):
            break
    process.poll()
    return {
        "process_group_absent": not group_exists(pgid),
        "leader_reaped": process.returncode is not None,
        "cleanup_seconds": time.monotonic() - began,
    }


def contract_matches(actual, expected) -> bool:
    """JSON booleans must not pass integer/shape contracts via Python equality."""
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            contract_matches(actual[key], value) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(
            contract_matches(a, b) for a, b in zip(actual, expected, strict=True)
        )
    return actual == expected


def verify_result(result: dict, job: dict, worker_pid: int) -> None:
    expected = {
        "status": SUCCESS,
        "nonce": job["nonce"],
        "worker_pid": worker_pid,
        "worker_pgid": worker_pid,
        "zip_sha256": ZIP_SHA256,
        "zip_size": ZIP_SIZE,
        "model_sha256": MODEL_SHA256,
        "model_size": MODEL_SIZE,
        "official_published_zip_digest": None,
        "forward_count": 1,
        "requested_outputs": ["conv3d_36"],
        "providers": ["CPUExecutionProvider"],
        "python_path": job["python"],
        "platform_machine": platform.machine(),
        "session_options": {
            "intra_op_num_threads": 1,
            "inter_op_num_threads": 1,
            "execution_mode": "ORT_SEQUENTIAL",
        },
        "input": {
            "name": "input",
            "shape": list(INPUT_SHAPE),
            "dtype": "float32",
            "c_contiguous": True,
            "sha256": INPUT_SHA256,
        },
    }
    for key, value in expected.items():
        if key not in result or not contract_matches(result[key], value):
            raise ValueError("worker result contract mismatch: " + key)
    versions = result.get("versions")
    if (
        not isinstance(versions, dict)
        or versions.get("onnxruntime") != ORT_VERSION
        or not isinstance(versions.get("numpy"), str)
        or not versions["numpy"]
    ):
        raise ValueError("worker dependency versions missing/changed")
    for key in (
        "session_seconds",
        "forward_seconds",
        "validation_seconds",
        "worker_full_wall_seconds",
    ):
        value = result.get(key)
        if (
            isinstance(value, bool)
            or not isinstance(value, (float, int))
            or not math.isfinite(value)
            or value < 0
        ):
            raise ValueError("worker timing missing/invalid: " + key)
    if (
        sum(result[key] for key in ("session_seconds", "forward_seconds", "validation_seconds"))
        > result["worker_full_wall_seconds"] + 1e-6
    ):
        raise ValueError("worker timing inconsistent")
    output = result.get("output", {})
    for key, value in {
        "name": "conv3d_36",
        "shape": list(OUTPUT_SHAPE),
        "dtype": "float32",
        "element_count": 8192000,
        "all_finite": True,
    }.items():
        if not contract_matches(output.get(key), value):
            raise ValueError("worker output contract mismatch: " + key)
    if not isinstance(output.get("sha256"), str) or not re.fullmatch(
        r"[0-9a-f]{64}", output["sha256"]
    ):
        raise ValueError("worker output hash missing/invalid")
    for key in ("minimum", "maximum", "max_channel_sum_error"):
        value = output.get(key)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise ValueError("worker probability summary invalid")
    if (
        not -1e-6 <= output["minimum"] <= output["maximum"] <= 1 + 1e-6
        or not 0 <= output["max_channel_sum_error"] <= 1e-5
    ):
        raise ValueError("worker probability summary out of contract")
    metadata = result.get("output_metadata")
    if not isinstance(metadata, list):
        raise ValueError("output metadata missing")
    chosen = [
        item for item in metadata if isinstance(item, dict) and item.get("name") == "conv3d_36"
    ]
    if (
        len(chosen) != 1
        or not metadata_shape_matches(chosen[0].get("shape"), OUTPUT_SHAPE)
        or chosen[0].get("type") != "tensor(float)"
    ):
        raise ValueError("output metadata does not match selected output")


def supervise(
    *,
    zip_path: Path,
    run_dir: Path,
    python: str,
    timeout=TIMEOUT_SECONDS,
    rss_limit=RSS_LIMIT_BYTES,
    interval=SAMPLE_INTERVAL_SECONDS,
    sampler=sample_rss,
    command_factory=None,
) -> dict:
    """One attempt. Injectable sampler/fake command support tests, not CLI options."""
    if (
        os.name != "posix"
        or not 0 < timeout <= TIMEOUT_SECONDS
        or not 0 < rss_limit <= RSS_LIMIT_BYTES
        or not 0 < interval <= SAMPLE_INTERVAL_SECONDS
    ):
        raise ValueError("unsupported platform or expanded resource budget")
    python = absolute_python(python)
    start = time.monotonic()
    deadline = start + timeout
    run_dir = Path(run_dir).absolute()
    run_dir.mkdir(parents=False, exist_ok=False)
    job = {
        "protocol": 1,
        "nonce": uuid.uuid4().hex,
        "zip": str(Path(zip_path).absolute()),
        "python": python,
        "input_sha256": INPUT_SHA256,
    }
    job_path = run_dir / "job.json"
    write_json_new(job_path, job)
    summary = {
        "status": "blocked",
        "nonce": job["nonce"],
        "python_path": python,
        "platform_machine": platform.machine(),
        "timeout_seconds": timeout,
        "rss_stop_line_bytes": rss_limit,
        "rss_sample_interval_seconds": interval,
        "rss_is_sampled_not_hard_cap": True,
        "attempt_count": 1,
        "official_published_zip_digest": None,
        "scope": "synthetic single patch technical only; no efficacy, full-volume, DICOM, or product admission",
        "limits": [
            "sampled RSS can overshoot between samples",
            "output-only request does not guarantee other graph branches were not allocated",
            "GO and result provenance are process controls, not a security boundary",
            "SIGKILL or supervisor crash can bypass finally; no external watchdog protection",
        ],
        "go_sent": False,
    }
    process = None
    samples = []
    last_sample = start
    max_gap = 0.0
    cleanup = {"process_group_absent": True, "leader_reaped": True, "cleanup_seconds": 0.0}
    with (run_dir / "stdout.log").open("x") as stdout, (run_dir / "stderr.log").open("x") as stderr:
        try:
            command = (
                command_factory(job_path)
                if command_factory
                else [python, str(Path(__file__).absolute()), "--hidden-worker", str(job_path)]
            )
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
                text=True,
            )
            if os.getpgid(process.pid) != process.pid or process.pid == os.getpgrp():
                raise ValueError("worker process group is not independently isolated")
            summary["worker_pgid"] = process.pid
            summary["parent_pgid"] = os.getpgrp()
            next_sample = time.monotonic()
            while True:
                now = time.monotonic()
                if now >= deadline:
                    summary.update(status="time_out", error="total supervised deadline reached")
                    break
                if process.poll() is not None:
                    summary["worker_exit_code"] = process.returncode
                    summary["status"] = "runtime_failure"
                    if process.returncode != 0:
                        summary["error"] = "worker exited nonzero"
                    elif not samples or not summary["go_sent"]:
                        summary["error"] = "worker exited without guarded GO and RSS evidence"
                    else:
                        summary["status"] = "pending_result_verification"
                    break
                if now >= next_sample:
                    try:
                        rss = sampler(process.pid, min(2.0, max(0.001, deadline - now)))
                        if isinstance(rss, bool) or not isinstance(rss, int) or rss < 0:
                            raise RuntimeError("RSS sampler did not return nonnegative bytes")
                    except Exception as error:
                        summary.update(status="blocked", error=f"RSS monitoring failed: {error}")
                        break
                    measured = time.monotonic()
                    max_gap = max(max_gap, measured - last_sample)
                    last_sample = measured
                    samples.append({"elapsed_seconds": measured - start, "rss_bytes": rss})
                    if measured >= deadline:
                        summary.update(
                            status="time_out", error="deadline reached during RSS sampling"
                        )
                        break
                    if rss >= rss_limit:
                        summary.update(
                            status="resource_limited", error="sampled group RSS reached stop line"
                        )
                        break
                    next_sample = measured + interval
                if not summary["go_sent"] and samples and (run_dir / "ready.json").exists():
                    ready = read_small_json(run_dir / "ready.json")
                    if ready != {"nonce": job["nonce"], "pid": process.pid, "pgid": process.pid}:
                        raise ValueError("worker READY handshake mismatch")
                    # Fresh sample immediately before GO, not only an earlier startup sample.
                    next_sample = 0.0
                    rss = sampler(process.pid, min(2.0, max(0.001, deadline - time.monotonic())))
                    if isinstance(rss, bool) or not isinstance(rss, int) or rss < 0:
                        raise RuntimeError("RSS monitor invalid before GO")
                    measured = time.monotonic()
                    max_gap = max(max_gap, measured - last_sample)
                    last_sample = measured
                    samples.append({"elapsed_seconds": measured - start, "rss_bytes": rss})
                    if measured >= deadline or rss >= rss_limit:
                        summary.update(
                            status="time_out" if measured >= deadline else "resource_limited",
                            error="budget reached before GO",
                        )
                        break
                    process.stdin.write(f"GO {job['nonce']}\n")
                    process.stdin.flush()
                    summary["go_sent"] = True
                    next_sample = measured + interval
                time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
        except KeyboardInterrupt:
            summary.update(status="blocked", error="cancelled by KeyboardInterrupt")
        except Exception as error:
            summary.update(status="blocked", error=f"{type(error).__name__}: {error}")
        finally:
            runtime_end = time.monotonic()
            max_gap = max(max_gap, runtime_end - last_sample)
            if process is not None:
                try:
                    with scoped_cancel_signals(ignore=True):
                        cleanup = cleanup_group(process)
                except OSError as error:
                    cleanup = {
                        "process_group_absent": False,
                        "leader_reaped": False,
                        "cleanup_seconds": None,
                        "error": str(error),
                    }
                summary["worker_exit_code"] = process.returncode
                if process.stdin is not None:
                    process.stdin.close()
    summary.update(
        cleanup=cleanup,
        rss_sample_count=len(samples),
        rss_samples=samples,
        peak_group_rss_bytes=max((sample["rss_bytes"] for sample in samples), default=None),
        max_sample_gap_seconds=max_gap,
        supervised_runtime_seconds=runtime_end - start,
    )
    summary["last_observed_worker_phase"] = "unknown"
    if cleanup["process_group_absent"] and process is not None:
        for name in ("staging", "session-starting", "forward-starting", "validation-starting"):
            phase_path = run_dir / f"phase-{name}.json"
            if phase_path.exists():
                try:
                    phase = read_small_json(phase_path)
                    if phase.get("nonce") == job["nonce"] and phase.get("pid") == process.pid:
                        summary["last_observed_worker_phase"] = phase.get("phase", "unknown")
                except (OSError, ValueError):
                    pass
    summary["phase_limit"] = (
        "phase is last observed entry only; partial/missing results do not prove no session or forward occurred"
    )
    if not cleanup["process_group_absent"] or not cleanup["leader_reaped"]:
        summary.update(status="blocked", error="worker group cleanup could not be confirmed")
    elif summary["status"] == "pending_result_verification":
        try:
            result = read_small_json(run_dir / "result.json")
            verify_result(result, job, process.pid)
            summary.update(status=SUCCESS, result=result)
        except Exception as error:
            summary.update(status="runtime_failure", error=f"result rejected: {error}")
    summary["full_wall_seconds"] = time.monotonic() - start
    if summary["status"] == SUCCESS and time.monotonic() >= deadline:
        summary.update(
            status="time_out", error="deadline reached before result acceptance/cleanup completed"
        )
        summary.pop("result", None)
    write_json_new(run_dir / "supervisor.json", summary)
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", type=Path)
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--python")
    parser.add_argument("--hidden-worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.hidden_worker:
        return worker(args.hidden_worker)
    if args.zip is None or args.run_dir is None or args.python is None:
        parser.error("--zip, --run-dir, and --python are required")
    if args.zip.absolute() != FIXED_ZIP:
        parser.error("only the existing fixed Raidionics ZIP is authorized")
    # Real runs must stay under the ignored research artifact area.
    try:
        with scoped_cancel_signals():
            run_dir = approved_run_dir(args.run_dir)
            result = supervise(zip_path=args.zip, run_dir=run_dir, python=args.python)
    except (Exception, KeyboardInterrupt) as error:
        print(json.dumps({"status": "blocked", "error": str(error)}))
        return 2
    print(
        json.dumps(
            {
                key: result.get(key)
                for key in (
                    "status",
                    "full_wall_seconds",
                    "peak_group_rss_bytes",
                    "rss_sample_count",
                    "cleanup",
                    "error",
                )
            }
        )
    )
    return 0 if result["status"] == SUCCESS else 2


if __name__ == "__main__":
    raise SystemExit(main())
