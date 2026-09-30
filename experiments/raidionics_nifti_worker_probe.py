"""Research-only supervised NIfTI ingest, with no model loading or forward pass.

A fresh compute child consumes the fixed source intent after guarded GO. A second
child independently reads and hashes the same source under one deadline/RSS budget.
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
from experiments import raidionics_cpu_patch_probe as control

VERSION = "research-nifti-ingest-v1"
SUCCESS = "accepted_research_ingest_only"
THREAD_ENV = {name: "1" for name in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS",
                                     "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS", "BLIS_NUM_THREADS")}
MAX_REPORT_BYTES = 4 * 1024**2
SHA = re.compile(r"[0-9a-f]{64}\Z")
NONCE = re.compile(r"[0-9a-f]{32}\Z")


def json_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(json_bytes(value)).hexdigest()


def file_sha(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_REPORT_BYTES:
        raise ValueError("missing, linked, or oversized protocol file")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def code_hashes():
    root = Path(__file__).absolute().parents[1]
    return {name: file_sha(root / name) for name in (
        "experiments/raidionics_nifti_worker_probe.py", "experiments/raidionics_nifti_intent.py",
        "experiments/raidionics_cpu_patch_probe.py")}


def validate_job(job, root, intent_json):
    stage = job.get("stage")
    basic = {"protocol", "stage", "nonce", "python", "intent_sha256", "code_sha256", "thread_env"}
    extra = {"producer_pid", "producer_job_sha256", "producer_receipt_sha256"} if stage == "verify" else set()
    if stage not in ("compute", "verify") or set(job) != basic | extra:
        raise ValueError("invalid stage or job keys")
    if (job["protocol"] != VERSION or type(job["nonce"]) is not str or not NONCE.fullmatch(job["nonce"])
            or type(job["python"]) is not str or job["python"] != sys.executable
            or type(intent_json) is not str or not intent_json
            or type(job["intent_sha256"]) is not str or not SHA.fullmatch(job["intent_sha256"])
            or hashlib.sha256(intent_json.encode()).hexdigest() != job["intent_sha256"]
            or not control.contract_matches(job["code_sha256"], code_hashes())
            or not control.contract_matches(job["thread_env"], THREAD_ENV)
            or any(os.environ.get(key) != value for key, value in THREAD_ENV.items())):
        raise ValueError("job contract mismatch")
    if stage == "verify":
        if (type(job["producer_pid"]) is not int or job["producer_pid"] <= 0
                or any(type(job[key]) is not str or not SHA.fullmatch(job[key]) for key in
                       ("producer_job_sha256", "producer_receipt_sha256"))
                or file_sha(root / "compute-job.json") != job["producer_job_sha256"]
                or file_sha(root / "compute-result.json") != job["producer_receipt_sha256"]):
            raise ValueError("producer job or receipt changed")


def image_summary(intent):
    from experiments import raidionics_nifti_intent as nifti

    array, geometry = nifti.read_verified_image(intent)
    # read_verified_image returns C-contiguous storage. Hash a byte view, not a
    # second full-volume bytes object or a materialized Python list.
    if not array.flags.c_contiguous:
        raise ValueError("verified array must be contiguous")
    content_sha = hashlib.sha256(memoryview(array).cast("B")).hexdigest()
    return {"content_sha256": content_sha, "shape_ijk": list(array.shape),
            "dtype": array.dtype.str, "nbytes": int(array.nbytes), "geometry_sha256": digest(geometry)}


def receipt_base(job, job_path):
    return {"protocol": VERSION, "stage": job["stage"], "nonce": job["nonce"],
            "worker_pid": os.getpid(), "worker_pgid": os.getpgrp(), "python_path": sys.executable,
            "job_sha256": file_sha(job_path), "intent_sha256": job["intent_sha256"],
            "code_sha256": job["code_sha256"], "thread_env": THREAD_ENV,
            "model_session_count": 0, "real_forward_count": 0}


def check_receipt(receipt, job, pid, job_hash, intent):
    stage = job["stage"]
    expected = {"protocol": VERSION, "stage": stage, "nonce": job["nonce"], "worker_pid": pid,
                "worker_pgid": pid, "python_path": job["python"], "job_sha256": job_hash,
                "intent_sha256": job["intent_sha256"], "code_sha256": job["code_sha256"],
                "thread_env": THREAD_ENV, "model_session_count": 0, "real_forward_count": 0,
                "status": "computed_ingest_only" if stage == "compute" else "verified_ingest_only"}
    keys = set(expected) | {"image"} | ({"producer_receipt_sha256"} if stage == "verify" else set())
    if not isinstance(receipt, dict) or set(receipt) != keys:
        raise ValueError("incomplete or extra receipt fields")
    for key, value in expected.items():
        if not control.contract_matches(receipt[key], value):
            raise ValueError("receipt contract mismatch: " + key)
    if stage == "verify" and receipt["producer_receipt_sha256"] != job["producer_receipt_sha256"]:
        raise ValueError("producer receipt hash mismatch")
    image = receipt["image"]
    if not isinstance(image, dict) or set(image) != {"content_sha256", "shape_ijk", "dtype", "nbytes", "geometry_sha256"}:
        raise ValueError("image summary malformed")
    for key in ("content_sha256", "geometry_sha256"):
        if type(image[key]) is not str or not SHA.fullmatch(image[key]):
            raise ValueError("image digest malformed")
    geometry = intent.payload["geometry"]
    import numpy as np

    expected_bytes = int(np.prod(geometry["shape_ijk"])) * np.dtype(geometry["dtype"]).itemsize
    if (not control.contract_matches(image["shape_ijk"], geometry["shape_ijk"])
            or image["dtype"] != geometry["dtype"] or type(image["nbytes"]) is not int
            or image["nbytes"] != expected_bytes or image["geometry_sha256"] != digest(geometry)):
        raise ValueError("image summary differs from intent")


def worker(job_path):
    job_path = Path(job_path).absolute()
    root = job_path.parent
    try:
        job = control.read_small_json(job_path)
        stage, nonce = job.get("stage"), job.get("nonce")
        if (stage not in ("compute", "verify") or type(nonce) is not str or not NONCE.fullmatch(nonce)
                or job_path.name != stage + "-job.json"):
            raise ValueError("invalid worker job path/stage/nonce")
    except Exception:
        return 2
    ready = {"nonce": nonce, "pid": os.getpid(), "pgid": os.getpgrp(), "stage": stage}
    control.write_json_new(root / (stage + "-ready.json"), ready)
    try:
        if sys.stdin.readline() != f"GO {nonce}\n":
            raise ValueError("missing guarded GO")
        intent_json = sys.stdin.readline(64 * 1024 + 1)
        if not intent_json.endswith("\n") or len(intent_json) > 64 * 1024:
            raise ValueError("bounded intent payload required after GO")
        intent_json = intent_json[:-1]
        validate_job(job, root, intent_json)
        from experiments.raidionics_nifti_intent import NiftiSourceIntent

        intent = NiftiSourceIntent(intent_json.encode())
        control.write_json_new(root / (stage + "-started.json"), ready)
        result = receipt_base(job, job_path)
        if stage == "verify":
            producer_job = control.read_small_json(root / "compute-job.json")
            producer = control.read_small_json(root / "compute-result.json")
            check_receipt(producer, producer_job, job["producer_pid"], job["producer_job_sha256"], intent)
            if producer_job["intent_sha256"] != job["intent_sha256"]:
                raise ValueError("intent changed between stages")
        result["image"] = image_summary(intent)
        if stage == "verify":
            if not control.contract_matches(result["image"], producer["image"]):
                raise ValueError("independent image read differs")
            result.update(status="verified_ingest_only", producer_receipt_sha256=job["producer_receipt_sha256"])
        else:
            result["status"] = "computed_ingest_only"
        if file_sha(job_path) != result["job_sha256"]:
            raise ValueError("job changed during stage")
        control.write_json_new(root / (stage + "-result.json"), result)
        return 0
    except Exception as error:
        # Only the exception class is persisted: library errors may contain case paths.
        control.write_json_new(root / (stage + "-failure.json"), {"nonce": nonce, "error_type": type(error).__name__})
        return 2


def limit_child_files():
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_REPORT_BYTES, MAX_REPORT_BYTES))


def supervised_stage(job, job_path, *, intent, python, deadline, start, rss_limit, interval, sampler,
                    command_factory, prior_pgids=()):
    stage, root = job["stage"], job_path.parent
    summary = {"stage": stage, "status": "blocked", "go_sent": False, "rss_samples": [],
               "post_go_rss_sample_count": 0}
    process = None
    cleanup = {"process_group_absent": True, "leader_reaped": True}
    last_sample = next_sample = time.monotonic()
    job_hash = file_sha(job_path)

    def record(rss, measured):
        nonlocal last_sample
        samples = summary["rss_samples"]
        samples.append({"elapsed_seconds": measured - start, "rss_bytes": rss})
        if len(samples) > 128:
            del samples[1]
        summary["rss_sample_count"] = summary.get("rss_sample_count", 0) + 1
        summary["peak_group_rss_bytes"] = max(summary.get("peak_group_rss_bytes", 0), rss)
        summary["max_sample_gap_seconds"] = max(summary.get("max_sample_gap_seconds", 0.), measured - last_sample)
        if summary["go_sent"]:
            summary["post_go_rss_sample_count"] += 1
        last_sample = measured

    env = dict(os.environ, **THREAD_ENV, PYTHONDONTWRITEBYTECODE="1", CUDA_VISIBLE_DEVICES="")
    try:
        command = (command_factory(stage, job_path) if command_factory else
                   [python, str(Path(__file__).absolute()), "--hidden-worker", str(job_path)])
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, env=env, start_new_session=True,
                                   preexec_fn=limit_child_files, text=True)
        summary["pgid"] = process.pid
        if type(process.pid) is not int or process.pid <= 0 or process.pid in prior_pgids:
            raise ValueError("invalid or reused worker process-group identifier")
        if os.getpgid(process.pid) != process.pid or process.pid == os.getpgrp():
            raise ValueError("child group not independently isolated")
        while True:
            now = time.monotonic()
            if now >= deadline:
                summary.update(status="time_out", error="shared deadline reached")
                break
            if summary["go_sent"] and not summary["post_go_rss_sample_count"]:
                rss = sampler(process.pid, min(2., max(.001, deadline - now)))
                if type(rss) is not int or rss < 0:
                    raise RuntimeError("RSS monitor invalid after GO")
                measured = time.monotonic()
                record(rss, measured)
                if measured >= deadline or rss >= rss_limit:
                    summary.update(status="time_out" if measured >= deadline else "resource_limited",
                                   error="deadline/RSS stop line reached after GO")
                    break
                next_sample = measured + interval
            if process.poll() is not None:
                if (process.returncode == 0 and summary["go_sent"] and summary["rss_samples"]
                        and summary["post_go_rss_sample_count"] > 0):
                    summary["status"] = "pending_receipt"
                else:
                    summary["status"] = "runtime_failure"
                    if summary["go_sent"] and not summary["post_go_rss_sample_count"]:
                        summary["error"] = "worker exited before a post-GO RSS sample"
                break
            if now >= next_sample:
                rss = sampler(process.pid, min(2., max(.001, deadline - now)))
                if type(rss) is not int or rss < 0:
                    raise RuntimeError("RSS monitor returned invalid sample")
                measured = time.monotonic()
                record(rss, measured)
                if measured >= deadline or rss >= rss_limit:
                    summary.update(status="time_out" if measured >= deadline else "resource_limited",
                                   error="deadline/RSS stop line reached")
                    break
                next_sample = measured + interval
            ready_path = root / (stage + "-ready.json")
            if not summary["go_sent"] and ready_path.exists():
                ready = control.read_small_json(ready_path)
                if not control.contract_matches(ready, {"nonce": job["nonce"], "pid": process.pid,
                                                         "pgid": process.pid, "stage": stage}):
                    raise ValueError("READY contract mismatch")
                rss = sampler(process.pid, min(2., max(.001, deadline - time.monotonic())))
                if type(rss) is not int or rss < 0:
                    raise RuntimeError("RSS monitor invalid before GO")
                measured = time.monotonic()
                record(rss, measured)
                if measured >= deadline or rss >= rss_limit:
                    summary.update(status="time_out" if measured >= deadline else "resource_limited",
                                   error="budget reached before GO")
                    break
                process.stdin.write(f"GO {job['nonce']}\n{intent.canonical_json.decode()}\n")
                process.stdin.flush()
                summary["go_sent"] = True
                next_sample = measured
            time.sleep(min(.01, max(0., deadline - time.monotonic())))
    except KeyboardInterrupt:
        summary.update(status="cancelled", error="supervisor cancelled")
    except Exception as error:
        summary.update(status="blocked", error=f"{type(error).__name__}")
    finally:
        if process:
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
        summary.update(status="blocked", error="group cleanup not confirmed")
    elif summary["status"] == "pending_receipt":
        try:
            if file_sha(job_path) != job_hash:
                raise ValueError("job changed")
            receipt = control.read_small_json(root / (stage + "-result.json"))
            check_receipt(receipt, job, process.pid, job_hash, intent)
            summary.update(status="stage_accepted", receipt=receipt)
        except Exception:
            summary.update(status="runtime_failure", error="receipt rejected")
    if time.monotonic() >= deadline:
        summary.update(status="time_out", error="deadline reached before receipt acceptance/cleanup")
        summary.pop("receipt", None)
    return summary


def supervise(*, intent, run_dir, python, timeout=900., rss_limit=16 * 1024**3,
              interval=.5, sampler=control.sample_rss, command_factory=None):
    """Exactly one compute/verify attempt. Injections are Python testing API only."""
    from experiments.raidionics_nifti_intent import NiftiSourceIntent

    if (not isinstance(intent, NiftiSourceIntent) or os.name != "posix"
            or type(timeout) not in (int, float) or not 0 < timeout <= 900
            or type(rss_limit) is not int or not 0 < rss_limit <= 16 * 1024**3
            or type(interval) not in (int, float) or not 0 < interval <= .5):
        raise ValueError("invalid intent or expanded supervision budget")
    python = control.absolute_python(python)
    root = control.approved_run_dir(run_dir, root=control.ARTIFACT_ROOT)
    root.mkdir(parents=False, mode=0o700)
    start = time.monotonic()
    deadline = start + timeout
    job = {"protocol": VERSION, "stage": "compute", "nonce": uuid.uuid4().hex, "python": python,
           "intent_sha256": intent.sha256,
           "code_sha256": code_hashes(), "thread_env": THREAD_ENV}
    summary = {"status": "blocked", "protocol": VERSION, "attempt_count": 1, "stages": [],
               "nonce": job["nonce"], "intent_sha256": intent.sha256, "timeout_seconds": timeout,
               "rss_stop_line_bytes": rss_limit, "sample_interval_seconds": interval,
               "rss_is_sampled_not_hard_cap": True, "monitor_kind": "real_ps_group_rss" if sampler is control.sample_rss else "injected_test_sampler",
               "scope": "research NIfTI ingest only; no model session, forward, or product admission"}
    with control.scoped_cancel_signals():
        try:
            compute_path = root / "compute-job.json"
            control.write_json_new(compute_path, job)
            first = supervised_stage(job, compute_path, intent=intent, python=python, deadline=deadline, start=start,
                                     rss_limit=rss_limit, interval=interval, sampler=sampler,
                                     command_factory=command_factory)
            summary["stages"].append(first)
            if first["status"] != "stage_accepted":
                summary.update(status=first["status"], error=first.get("error"))
            else:
                verify_job = dict(job, stage="verify", producer_pid=first["pgid"],
                                  producer_job_sha256=file_sha(compute_path),
                                  producer_receipt_sha256=file_sha(root / "compute-result.json"))
                verify_path = root / "verify-job.json"
                control.write_json_new(verify_path, verify_job)
                second = supervised_stage(verify_job, verify_path, intent=intent, python=python, deadline=deadline, start=start,
                                          rss_limit=rss_limit, interval=interval, sampler=sampler,
                                          command_factory=command_factory, prior_pgids=(first["pgid"],))
                summary["stages"].append(second)
                if second["status"] == "stage_accepted":
                    if second["pgid"] == first["pgid"]:
                        second.update(status="runtime_failure", error="worker process group was reused")
                    elif not control.contract_matches(second["receipt"]["image"], first["receipt"]["image"]):
                        second.update(status="runtime_failure", error="independent summary differs")
                summary.update(status=SUCCESS if second["status"] == "stage_accepted" else second["status"])
                if second.get("error"):
                    summary["error"] = second["error"]
        except KeyboardInterrupt:
            summary.update(status="cancelled", error="supervisor cancelled between stages")
        except Exception as error:
            summary.update(status="blocked", error=type(error).__name__)
    if time.monotonic() >= deadline:
        summary.update(status="time_out", error="shared total deadline reached")
    summary["full_wall_seconds"] = time.monotonic() - start
    summary["computation_accepted"] = bool(summary["stages"] and summary["stages"][0]["status"] == "stage_accepted")
    summary["verification_accepted"] = len(summary["stages"]) == 2 and summary["stages"][1]["status"] == "stage_accepted"
    summary["overall_accepted"] = summary["status"] == SUCCESS
    control.write_json_new(root / "supervisor.json", summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hidden-worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.hidden_worker is None:
        parser.error("research probe has no external data CLI")
    return worker(args.hidden_worker)


if __name__ == "__main__":
    raise SystemExit(main())
