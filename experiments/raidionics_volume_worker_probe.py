"""Supervised whole-volume SYNTHETIC/fake research chain, never model inference.

Two isolated processes (compute then independent disk verification) share one
sampled RSS/deadline budget. Both wait for nonce-bound GO before scientific or
cached-source imports. CLI has no arbitrary worker or external DICOM input.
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

VERSION = "synthetic-whole-volume-worker-v1"
SOURCE_SHA = "18670d7909898b78879e31cd75c963bf5dd879e3"
SOURCE_ROOT = control.ARTIFACT_ROOT / ("backend-source-" + SOURCE_SHA)
CASES = ("axial", "anisotropic", "oblique")
SUCCESS = "accepted_synthetic_fake_volume_only"
THREAD_ENV = {name: "1" for name in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS",
                                     "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS", "BLIS_NUM_THREADS")}
MAX_FILE_BYTES = 4 * 1024**2


def sha_file(path):
    if path.is_symlink() or any(p.is_symlink() for p in path.parents) or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("missing, oversized, or symlink file: " + str(path))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def json_digest(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def code_paths():
    root = Path(__file__).absolute().parents[1]
    return {name: root / name for name in (
        "experiments/raidionics_volume_worker_probe.py", "experiments/raidionics_cpu_patch_probe.py",
        "experiments/raidionics_dicom_io_probe.py", "experiments/raidionics_pipeline_probe.py",
        "experiments/raidionics_geometry_probe.py", "study_data.py", "dicom_geometry.py")}


def code_hashes():
    return {name: sha_file(path) for name, path in code_paths().items()}


def validate_job(job):
    expected = {"protocol": VERSION, "source_commit": SOURCE_SHA if job.get("mode") == "cached" else None,
                "code_sha256": code_hashes(), "thread_env": THREAD_ENV}
    for key, value in expected.items():
        if not control.contract_matches(job.get(key), value):
            raise ValueError("current job/code contract mismatch: " + key)
    if job.get("mode") not in ("analytic", "cached") or job.get("stage") not in ("compute", "verify"):
        raise ValueError("unsupported synthetic stage/mode")
    cases = job.get("cases")
    if not isinstance(cases, list) or not cases or len(set(cases)) != len(cases) or any(c not in CASES for c in cases):
        raise ValueError("only fixed generated cases are allowed")
    if job.get("source_root") != (str(SOURCE_ROOT) if job["mode"] == "cached" else None):
        raise ValueError("only fixed cached source root is allowed")
    if not isinstance(job.get("nonce"), str) or len(job["nonce"]) != 32:
        raise ValueError("invalid nonce")
    if any(os.environ.get(key) != value for key, value in THREAD_ENV.items()):
        raise ValueError("fixed thread environment missing")


def source_functions(job):
    # This import and source read are strictly after guarded GO in both children.
    from experiments import raidionics_dicom_io_probe as io
    if job["mode"] == "analytic":
        return io, None, "analytic-IO-only-no-source-execution"
    for relative in ("source_manifest.json", *io.pipeline.SOURCE_FILES):
        sha_file(SOURCE_ROOT / relative)
    functions, evidence = io.pipeline.load_functions(SOURCE_ROOT)
    scope = {"source_commit": SOURCE_SHA, "source_file_sha256": io.pipeline.SOURCE_FILES,
             "executed_functions_digest": io.digest_json(evidence), "scope": "cached-hash-pinned-source-subset"}
    return io, functions, scope


def case_receipt(work, case):
    sidecar = work / case / "artifacts" / "provenance.json"
    manifest = control.read_small_json(sidecar)
    return {"case": case, "provenance_sha256": sha_file(sidecar), "request_digest": manifest["request_digest"],
            "source_binding_digest": manifest["request"]["source_binding"]["digest"],
            "geometry_digest": json_digest(manifest["request"]["geometry_binding"]),
            "artifact_sha256": manifest["artifacts"]}


def receipt_base(job, job_path):
    return {"protocol": VERSION, "stage": job["stage"], "nonce": job["nonce"],
            "worker_pid": os.getpid(), "worker_pgid": os.getpgrp(), "python_path": sys.executable,
            "job_sha256": sha_file(job_path), "mode": job["mode"], "source_commit": job["source_commit"],
            "code_sha256": job["code_sha256"], "thread_env": {key: os.environ.get(key) for key in THREAD_ENV},
            "model_session_count": 0, "real_forward_count": 0, "patient_reads": False}


def check_receipt(receipt, job, pid, job_hash):
    expected = {"protocol": VERSION, "stage": job["stage"], "nonce": job["nonce"],
                "worker_pid": pid, "worker_pgid": pid, "python_path": job["python"],
                "job_sha256": job_hash, "mode": job["mode"], "source_commit": job["source_commit"],
                "code_sha256": job["code_sha256"], "thread_env": THREAD_ENV,
                "model_session_count": 0, "real_forward_count": 0, "patient_reads": False,
                "status": "computed_fake_only" if job["stage"] == "compute" else "verified_fake_only"}
    for key, value in expected.items():
        if not control.contract_matches(receipt.get(key), value):
            raise ValueError("receipt contract mismatch: " + key)
    cases = receipt.get("cases")
    if not isinstance(cases, list) or len(cases) != len(job["cases"]):
        raise ValueError("receipt case contract mismatch")
    keys = {"case", "provenance_sha256", "request_digest", "source_binding_digest", "geometry_digest", "artifact_sha256"}
    for item, case in zip(cases, job["cases"], strict=True):
        if not isinstance(item, dict) or set(item) != keys or item["case"] != case:
            raise ValueError("partial or malformed per-case receipt")
        hashes = item["artifact_sha256"]
        if not isinstance(hashes, dict) or set(hashes) != {"input.nii", "candidate.nii"}:
            raise ValueError("artifact receipt contract mismatch")
        for value in [item[key] for key in keys - {"case", "artifact_sha256"}] + list(hashes.values()):
            if type(value) is not str or not re.fullmatch("[0-9a-f]{64}", value):
                raise ValueError("receipt digest must be lowercase SHA256")


def verify_outputs(job, producer):
    """Independent fresh source/file validation; always runs in watched verifier."""
    io, _, scope = source_functions(job)
    work = Path(job["work_dir"])
    results = []
    for case in job["cases"]:
        case_dir = work / case
        paths = [case_dir / "dicom" / f"scrambled-{k:03d}.dcm" for k in range(29)]
        allowed = {p.absolute() for p in paths}
        if set(p.absolute() for p in (case_dir / "dicom").iterdir()) != allowed:
            raise ValueError("incomplete or unexpected synthetic DICOM file set")
        for path in paths:
            sha_file(path)
        source, _ = io.load_source(paths)
        expected_base = f"1.2.826.0.1.3680043.10.543.20260926.{CASES.index(case) + 1}.1"
        if (source.study_uid != expected_base + ".1" or source.series_uid != expected_base + ".2"
                or {str(ds.SOPInstanceUID) for ds in source.datasets} != {expected_base + f".3.{k + 1}" for k in range(29)}):
            raise ValueError("wrong synthetic source identity")
        markers, _ = io.source_oracle(source, case)
        artifacts = case_dir / "artifacts"
        if set(p.name for p in artifacts.iterdir()) != {"input.nii", "candidate.nii", "provenance.json"}:
            raise ValueError("incomplete or unexpected candidate artifacts")
        for name in ("input.nii", "candidate.nii", "provenance.json"):
            sha_file(artifacts / name)
        manifest = control.read_small_json(artifacts / "provenance.json")
        result = io.validate_artifacts(artifacts, paths, case, manifest, markers, scope)
        if not result["geometry"]["voxel_exact_equal"]:
            raise ValueError("synthetic expected marker support mismatch")
        observed = case_receipt(work, case)
        claimed = producer["cases"][job["cases"].index(case)]
        if not control.contract_matches(claimed, observed):
            raise ValueError("producer source/file/digest receipt mismatch")
        results.append(observed)
    return results


def worker(job_path):
    job_path = Path(job_path).absolute()
    root = job_path.parent
    try:
        sha_file(job_path)
        job = control.read_small_json(job_path)
        stage, nonce = job.get("stage"), job.get("nonce")
        if (stage not in ("compute", "verify") or type(nonce) is not str or not re.fullmatch("[0-9a-f]{32}", nonce)
                or job_path.name != stage + "-job.json" or job.get("work_dir") != str(root / "work")):
            raise ValueError("invalid basic worker job path/stage/nonce")
    except Exception as error:
        print(json.dumps({"error": str(error)}))
        return 2
    ready = {"nonce": nonce, "pid": os.getpid(), "pgid": os.getpgrp(), "stage": stage}
    control.write_json_new(root / (stage + "-ready.json"), ready)
    try:
        if sys.stdin.readline() != f"GO {nonce}\n":
            raise ValueError("missing guarded nonce-bound GO")
        validate_job(job)
        control.write_json_new(root / (stage + "-started.json"), ready)
        result = receipt_base(job, job_path)
        if stage == "compute":
            io, functions, scope = source_functions(job)
            work = Path(job["work_dir"])
            work.mkdir()
            case_results = []
            for case in job["cases"]:
                io.run_case(work / case, case, functions, source_scope=scope)
                case_results.append(case_receipt(work, case))
            result.update(status="computed_fake_only", cases=case_results)
        else:
            producer_path = root / "compute-result.json"
            if sha_file(producer_path) != job["producer_receipt_sha256"]:
                raise ValueError("producer receipt changed before independent verification")
            producer = control.read_small_json(producer_path)
            producer_job_path = root / "compute-job.json"
            producer_job = control.read_small_json(producer_job_path)
            if sha_file(producer_job_path) != job["producer_job_sha256"]:
                raise ValueError("producer job changed")
            check_receipt(producer, producer_job, job["producer_pid"], job["producer_job_sha256"])
            result.update(status="verified_fake_only", cases=verify_outputs(job, producer),
                          producer_receipt_sha256=job["producer_receipt_sha256"])
        control.write_json_new(root / (stage + "-result.json"), result)
        return 0
    except Exception as error:
        control.write_json_new(root / (stage + "-failure.json"), {"nonce": nonce, "error": str(error)})
        return 2


def limit_child_files():
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE_BYTES, MAX_FILE_BYTES))


def supervised_stage(job, job_path, *, python, deadline, start, rss_limit, interval, sampler, command_factory):
    stage = job["stage"]
    root = job_path.parent
    summary = {"stage": stage, "status": "blocked", "go_sent": False, "rss_samples": []}
    process = None
    last_sample = time.monotonic()
    next_sample = last_sample
    cleanup = {"process_group_absent": True, "leader_reaped": True}
    job_hash = sha_file(job_path)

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
                    ready = control.read_small_json(ready_path)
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
            receipt = control.read_small_json(root / (stage + "-result.json"))
            check_receipt(receipt, job, process.pid, job_hash)
            if stage == "verify" and receipt.get("producer_receipt_sha256") != job["producer_receipt_sha256"]:
                raise ValueError("verification producer digest mismatch")
            summary.update(status="stage_accepted", receipt=receipt)
        except Exception as error:
            summary.update(status="runtime_failure", error="receipt rejected: " + str(error))
    if time.monotonic() >= deadline:
        summary.update(status="time_out", error="deadline reached before receipt acceptance/cleanup")
        summary.pop("receipt", None)
    return summary


def supervise(*, run_dir, python, mode="analytic", cases=CASES, source_root=None, timeout=900., rss_limit=16 * 1024**3,
              interval=.5, sampler=control.sample_rss, command_factory=None):
    """Exactly one attempt; injections are testing API only, never CLI fallbacks."""
    if (os.name != "posix" or type(timeout) not in (int, float) or not 0 < timeout <= 900
            or type(rss_limit) is not int or not 0 < rss_limit <= 16 * 1024**3
            or type(interval) not in (int, float) or not 0 < interval <= .5):
        raise ValueError("invalid or expanded supervision budget")
    if mode not in ("analytic", "cached") or not cases or any(c not in CASES for c in cases) or len(set(cases)) != len(cases):
        raise ValueError("only fixed synthetic modes/cases allowed")
    if source_root != (SOURCE_ROOT if mode == "cached" else None):
        raise ValueError("only fixed cached source root allowed")
    python = control.absolute_python(python)
    root = Path(run_dir).absolute()
    if root.is_symlink() or any(p.is_symlink() for p in root.parents):
        raise ValueError("run directory cannot traverse symlinks")
    root.mkdir(parents=False, exist_ok=False)
    start = time.monotonic()
    deadline = start + timeout
    job = {"protocol": VERSION, "stage": "compute", "nonce": uuid.uuid4().hex, "python": python,
           "mode": mode, "cases": list(cases), "source_root": str(source_root) if source_root else None,
           "source_commit": SOURCE_SHA if mode == "cached" else None, "work_dir": str(root / "work"),
           "code_sha256": code_hashes(), "thread_env": THREAD_ENV}
    summary = {"status": "blocked", "protocol": VERSION, "attempt_count": 1, "stages": [], "nonce": job["nonce"],
               "mode": mode, "cases": list(cases), "timeout_seconds": timeout, "rss_stop_line_bytes": rss_limit,
               "sample_interval_seconds": interval, "rss_is_sampled_not_hard_cap": True,
               "monitor_kind": "real_ps_group_rss" if sampler is control.sample_rss else "injected_test_sampler",
               "sample_detail_limit_per_stage": 128, "log_file_limit_bytes": MAX_FILE_BYTES,
               "scope": "whole synthetic/fake research file chain only; no real inference or product admission",
               "limits": ["RSS sampling can miss instantaneous peaks", "GO/provenance controls do not authenticate execution or enforce OS isolation",
                          "SIGKILL or supervisor crash can bypass cleanup; no external watchdog"]}
    with control.scoped_cancel_signals():
        try:
            compute_path = root / "compute-job.json"
            control.write_json_new(compute_path, job)
            first = supervised_stage(job, compute_path, python=python, deadline=deadline, start=start, rss_limit=rss_limit,
                                     interval=interval, sampler=sampler, command_factory=command_factory)
            summary["stages"].append(first)
            if first["status"] != "stage_accepted":
                summary.update(status=first["status"], error=first.get("error"))
            else:
                verify_job = dict(job, stage="verify", producer_pid=first["pgid"], producer_job_sha256=sha_file(compute_path),
                                  producer_receipt_sha256=sha_file(root / "compute-result.json"))
                verify_path = root / "verify-job.json"
                control.write_json_new(verify_path, verify_job)
                second = supervised_stage(verify_job, verify_path, python=python, deadline=deadline, start=start, rss_limit=rss_limit,
                                          interval=interval, sampler=sampler, command_factory=command_factory)
                summary["stages"].append(second)
                if second["status"] == "stage_accepted" and not control.contract_matches(second["receipt"]["cases"], first["receipt"]["cases"]):
                    second.update(status="runtime_failure", error="independent verifier and producer digest cases differ")
                summary.update(status=SUCCESS if second["status"] == "stage_accepted" else second["status"])
                if second.get("error"):
                    summary["error"] = second["error"]
        except KeyboardInterrupt:
            summary.update(status="cancelled", error="supervisor cancelled between stages")
        except Exception as error:
            summary.update(status="blocked", error=f"{type(error).__name__}: {error}")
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
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--python", default="/opt/miniconda3/envs/dicom_gui/bin/python")
    parser.add_argument("--source-root", type=Path)
    parser.add_argument("--analytic", action="store_true")
    parser.add_argument("--case", choices=CASES)
    parser.add_argument("--timeout", type=float, default=900.)
    parser.add_argument("--rss-limit", type=int, default=16 * 1024**3)
    args = parser.parse_args(argv)
    if args.hidden_worker:
        return worker(args.hidden_worker)
    try:
        if not args.run_dir or (args.analytic and args.source_root):
            raise ValueError("fresh run directory and exactly one synthetic mode required")
        result = supervise(run_dir=args.run_dir, python=args.python, mode="analytic" if args.analytic else "cached",
                           source_root=args.source_root, cases=(args.case,) if args.case else CASES,
                           timeout=args.timeout, rss_limit=args.rss_limit)
        print(json.dumps({"status": result["status"], "overall_accepted": result["overall_accepted"],
                          "report": str(args.run_dir / "supervisor.json")}))
        return 0 if result["overall_accepted"] else 2
    except Exception as error:
        print(json.dumps({"status": "blocked", "error": str(error), "report": None}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
