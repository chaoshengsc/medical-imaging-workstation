"""Research-only native-ijk NIfTI candidate runner; no product admission.

The public Python API accepts only an archive-bound image intent. A mode flag
is a capability selector, never authorization for running the fixed cases.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import resource
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).absolute().parents[1]))
from experiments import raidionics_case_runner as pinned
from experiments import raidionics_cpu_patch_probe as control
from experiments import raidionics_nifti_intent as nifti

VERSION = "research-nifti-candidate-v1"
SUCCESS = "accepted_research_fake_candidate_only"
THREAD_ENV = pinned.THREAD_ENV
MAX_REPORT_BYTES = 4 * 1024**2


def _digest_bytes(array):
    return hashlib.sha256(memoryview(array).cast("B")).hexdigest()


def _json_digest(value):
    return hashlib.sha256(nifti._json_bytes(value)).hexdigest()


def _source(intent):
    """Freeze native stored values before an exact, separate float32 conversion."""
    import numpy as np

    array, geometry = nifti.read_verified_image(intent)
    if not array.flags.c_contiguous:
        raise ValueError("native source must be contiguous")
    native_sha = _digest_bytes(array)
    model = np.ascontiguousarray(array, dtype=np.float32)
    if not np.isfinite(model).all() or not np.array_equal(model.astype(array.dtype), array):
        raise ValueError("lossy native-to-float32 conversion rejected")
    model.flags.writeable = False
    return array, model, geometry, {"source_bytes_sha256": intent.payload["source"]["sha256"],
        "native_sha256": native_sha, "native_dtype": array.dtype.str,
        "model_image_sha256": _digest_bytes(model), "model_dtype": model.dtype.str,
        "shape_ijk": list(array.shape), "geometry_sha256": _json_digest(geometry),
        "intent_sha256": intent.sha256}


def _checked_input(intent):
    import nibabel as nib
    import numpy as np

    native, model, geometry, binding = _source(intent)
    pinned.volume_guard(model)
    affine = np.asarray(geometry["affine_ras"], dtype=np.float64)
    image = nib.Nifti1Image(model, affine)
    image.set_qform(affine, code=1)
    image.set_sform(affine, code=1)
    image.header.set_xyzt_units("mm")
    return native, image, binding


def _prepare(intent):
    """Run bounded scientific preparation only inside a monitored worker."""
    _, image, binding = _checked_input(intent)
    functions, source_digest = pinned.load_functions()
    foreground, bbox, resampled, normalized = pinned.preprocess_image(image, functions)
    return functions, image, foreground, bbox, resampled, normalized, binding, source_digest


def _prepare_claim(prepared):
    """Bind the compute input to every scientific field in the prepare receipt."""
    _, image, foreground, bbox, resampled, normalized, binding, source_digest = prepared
    return {"binding": binding, "resampled_shape": list(resampled.shape),
            "source_shape": list(image.shape), "source_affine_ras": image.affine.tolist(),
            "crop_bbox": list(bbox), "foreground_shape": list(foreground.shape),
            "foreground_affine_ras": foreground.affine.tolist(),
            "resampled_affine_ras": resampled.affine.tolist(),
            "resampled_spacing_mm": [float(value) for value in resampled.header.get_zooms()[:3]],
            "normalized_sha256": _digest_bytes(normalized),
            "pinned_source_sha256": source_digest}


def _parameters():
    from experiments import raidionics_pipeline_probe as pipeline

    parameters = pipeline.config()
    parameters.system_acceleration = "cpu"
    parameters.training_activation_layer_type = "softmax"
    parameters.predictions_reconstruction_order = "resample_first"
    parameters.predictions_reconstruction_method = "thresholding"
    parameters.training_optimal_thresholds = [.5, .5]
    parameters.gpu_id = "-1"
    return parameters


def _candidate(intent, output, *, session=None, expected_prepare=None):
    if session is not None and type(session) is not pinned.FakeSession:
        raise ValueError("NIfTI candidate runner is exact-fake-only")
    import nibabel as nib
    import numpy as np

    prepared = _prepare(intent)
    functions, image, foreground, bbox, resampled, normalized, binding, source_digest = prepared
    preparation = _prepare_claim(prepared)
    if expected_prepare is not None and expected_prepare != preparation:
        raise ValueError("compute preparation differs from prepare receipt")
    facade = pinned.SessionFacade(session if session is not None else pinned.FakeSession())
    probabilities = functions["__run_predictions_patch"](normalized[None, ..., None], facade, _parameters())
    if (probabilities.shape != resampled.shape + (2,) or not np.isfinite(probabilities).all()
            or probabilities.min() < 0 or probabilities.max() > 1):
        raise ValueError("invalid stitched probability grid")
    channels = functions["reconstruct_post_predictions"](
        probabilities, _parameters(), bbox, image, foreground, resampled)
    if (channels.shape != image.shape + (2,) or channels.dtype != np.uint8
            or not np.isin(channels, (0, 1)).all()):
        raise ValueError("reconstructed source-grid channels invalid")
    mask = np.ascontiguousarray(channels[..., 1])
    affine = np.asarray(intent.payload["geometry"]["affine_ras"], dtype=np.float64)
    if not np.array_equal(image.affine, affine):
        raise ValueError("native affine changed during reconstruction")
    output = Path(output)
    output.mkdir(mode=0o700, exist_ok=False)
    candidate = nib.Nifti1Image(mask, affine)
    candidate.header.set_xyzt_units("mm")
    candidate.header.set_slope_inter(1, 0)
    candidate.set_qform(affine, code=1)
    candidate.set_sform(affine, code=1)
    nib.save(candidate, output / "candidate.nii")
    summary = {"binding": binding, "candidate_bytes_sha256": nifti._sha256_file(output / "candidate.nii")[0],
        "mask_sha256": _digest_bytes(mask), "mask_nbytes": int(mask.nbytes),
        "shape_ijk": list(mask.shape), "affine_ras": affine.tolist(),
        "patch_count": facade.patch_count, "pinned_source_sha256": source_digest,
        "resampled_shape": preparation["resampled_shape"],
        "normalized_sha256": preparation["normalized_sha256"],
        "mode": "fake", "real_session_count": 0, "real_forward_count": 0}
    return summary


def _verify_candidate(intent, output, expected):
    import nibabel as nib
    import numpy as np

    _, image, binding = _checked_input(intent)
    output = Path(output)
    path = output / "candidate.nii"
    if path.is_symlink() or not path.is_file() or path.stat().st_size > nifti.MAX_FILE_BYTES:
        raise ValueError("bounded candidate required")
    if _source(intent)[3] != binding or expected.get("binding") != binding:
        raise ValueError("independent source binding changed")
    if nifti._sha256_file(path)[0] != expected.get("candidate_bytes_sha256"):
        raise ValueError("candidate file bytes changed")
    candidate = nib.load(str(path), mmap=False)
    affine = np.asarray(intent.payload["geometry"]["affine_ras"], dtype=np.float64)
    if (candidate.shape != image.shape or candidate.get_data_dtype() != np.dtype("uint8")
            or candidate.header.get_xyzt_units()[0] != "mm" or candidate.dataobj.slope != 1
            or candidate.dataobj.inter != 0):
        raise ValueError("candidate source grid or storage invalid")
    qform, qcode = candidate.get_qform(coded=True)
    sform, scode = candidate.get_sform(coded=True)
    for form in (candidate.affine, qform, sform):
        if form is None or not np.allclose(form, affine, atol=nifti.AFFINE_ATOL_MM, rtol=0):
            raise ValueError("candidate affine differs from native RAS")
        if nifti._corner_world_error(form, affine, image.shape) > nifti.WORLD_ATOL_MM:
            raise ValueError("candidate world corners differ from native RAS")
    if qcode != 1 or scode != 1:
        raise ValueError("candidate qform/sform codes invalid")
    mask = np.ascontiguousarray(candidate.dataobj.get_unscaled())
    if (mask.dtype != np.uint8 or not np.isin(mask, (0, 1)).all()
            or mask.nbytes != expected.get("mask_nbytes")
            or _digest_bytes(mask) != expected.get("mask_sha256")
            or expected.get("shape_ijk") != list(mask.shape)
            or expected.get("affine_ras") != affine.tolist()
            or expected.get("mode") != "fake" or expected.get("real_session_count") != 0
            or expected.get("real_forward_count") != 0 or type(expected.get("patch_count")) is not int
            or expected["patch_count"] < 1):
        raise ValueError("candidate mask or receipt contract differs")
    return {"binding": binding, "candidate_bytes_sha256": expected["candidate_bytes_sha256"],
            "mask_sha256": _digest_bytes(mask), "mask_nbytes": int(mask.nbytes),
            "shape_ijk": list(mask.shape), "affine_ras": affine.tolist()}


def _read_json(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_REPORT_BYTES:
        raise ValueError("bounded protocol JSON required")
    result = json.loads(path.read_bytes())
    if type(result) is not dict:
        raise ValueError("protocol object required")
    return result


def _write_json(path, value):
    with Path(path).open("xb") as stream:
        stream.write(nifti._json_bytes(value))


def _job_hash(job_path):
    return hashlib.sha256(Path(job_path).read_bytes()).hexdigest()


def _worker(job_path):
    job_path = Path(job_path).absolute()
    root = job_path.parent
    try:
        job = _read_json(job_path)
        stage, nonce = job["stage"], job["nonce"]
        if (stage not in ("prepare", "compute", "verify") or job_path.name != f"{stage}-job.json"
                or type(nonce) is not str or len(nonce) != 32):
            return 2
        ready = {"nonce": nonce, "pid": os.getpid(), "pgid": os.getpgrp(), "stage": stage}
        _write_json(root / f"{stage}-ready.json", ready)
        if sys.stdin.readline() != f"GO {nonce}\n":
            raise ValueError("missing nonce-bound GO")
        raw = sys.stdin.readline(65537)
        if len(raw) > 65536 or not raw.endswith("\n"):
            raise ValueError("bounded intent after GO required")
        intent = nifti.NiftiSourceIntent(raw[:-1].encode())
        if (set(job) != {"version", "stage", "nonce", "python", "intent_sha256", "code_sha256", "mode", "previous"}
                or job["version"] != VERSION or job["python"] != sys.executable
                or job["intent_sha256"] != intent.sha256 or job["code_sha256"] != _code_hashes()
                or job["mode"] != "fake" or any(os.environ.get(k) != v for k, v in THREAD_ENV.items())):
            raise ValueError("job contract changed")
        _write_json(root / f"{stage}-started.json", ready)
        if stage == "prepare":
            result = _prepare_claim(_prepare(intent))
        elif stage == "compute":
            previous = _read_json(root / "prepare-result.json")
            if _json_digest(previous) != job["previous"]:
                raise ValueError("prepared receipt changed")
            result = _candidate(intent, root / "candidate", expected_prepare=previous["result"])
        else:
            previous = _read_json(root / "compute-result.json")
            if _json_digest(previous) != job["previous"]:
                raise ValueError("compute receipt changed")
            result = _verify_candidate(intent, root / "candidate", previous["result"])
        receipt = {"version": VERSION, "stage": stage, "nonce": nonce, "worker_pid": os.getpid(),
            "worker_pgid": os.getpgrp(), "job_sha256": _job_hash(job_path),
            "intent_sha256": intent.sha256, "result": result}
        _write_json(root / f"{stage}-result.json", receipt)
        return 0
    except Exception as error:
        _write_json(root / f"{job_path.stem.removesuffix('-job')}-failure.json",
                    {"error_type": type(error).__name__})
        return 2


def _code_hashes():
    root = Path(__file__).absolute().parents[1]
    names = ("experiments/raidionics_nifti_case_runner.py", "experiments/raidionics_nifti_intent.py",
             "experiments/raidionics_case_runner.py", "experiments/raidionics_pipeline_probe.py",
             "experiments/raidionics_geometry_probe.py", "experiments/raidionics_cpu_patch_probe.py")
    return {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in names}


def _stage(job, root, intent, python, deadline, start, rss_limit, interval, sampler, prior_pgids,
           command_factory):
    stage = job["stage"]
    job_path = root / f"{stage}-job.json"
    _write_json(job_path, job)
    frozen_job_sha256 = _job_hash(job_path)
    summary = {"stage": stage, "status": "blocked", "go_sent": False, "post_go_rss_sample_count": 0}
    process = None
    cleanup = {"process_group_absent": True, "leader_reaped": True}
    env = dict(os.environ, **THREAD_ENV, PYTHONDONTWRITEBYTECODE="1", CUDA_VISIBLE_DEVICES="")
    try:
        command = (command_factory(stage, job_path) if command_factory else
                   [python, str(Path(__file__).absolute()), "--hidden-worker", str(job_path)])
        process = subprocess.Popen(command,
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=env, start_new_session=True, text=True,
            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (nifti.MAX_FILE_BYTES, nifti.MAX_FILE_BYTES)))
        summary["pgid"] = process.pid
        if process.pid in prior_pgids or os.getpgid(process.pid) != process.pid or process.pid == os.getpgrp():
            raise ValueError("worker process group not fresh and isolated")
        next_sample = time.monotonic()
        while time.monotonic() < deadline:
            now = time.monotonic()
            if summary["go_sent"] and not summary["post_go_rss_sample_count"] or now >= next_sample:
                rss = sampler(process.pid, min(2., max(.001, deadline - now)))
                if type(rss) is not int or rss < 0:
                    raise ValueError("RSS monitor failed")
                measured = time.monotonic()
                summary["peak_group_rss_bytes"] = max(summary.get("peak_group_rss_bytes", 0), rss)
                if summary["go_sent"]:
                    summary["post_go_rss_sample_count"] += 1
                if measured >= deadline or rss >= rss_limit:
                    summary["status"] = "time_out" if measured >= deadline else "resource_limited"
                    break
                next_sample = measured + interval
            if process.poll() is not None:
                summary["status"] = "pending_receipt" if process.returncode == 0 and summary["post_go_rss_sample_count"] else "runtime_failure"
                break
            ready_path = root / f"{stage}-ready.json"
            if not summary["go_sent"] and ready_path.exists():
                if _read_json(ready_path) != {"nonce": job["nonce"], "pid": process.pid, "pgid": process.pid, "stage": stage}:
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
    elif summary["status"] == "pending_receipt":
        try:
            receipt = _read_json(root / f"{stage}-result.json")
            if (_job_hash(job_path) != frozen_job_sha256 or receipt["version"] != VERSION
                    or receipt["stage"] != stage or receipt["nonce"] != job["nonce"]
                    or receipt["worker_pid"] != process.pid or receipt["worker_pgid"] != process.pid
                    or receipt["job_sha256"] != _job_hash(job_path) or receipt["intent_sha256"] != intent.sha256
                    or not isinstance(receipt["result"], dict)):
                raise ValueError("receipt identity differs")
            summary.update(status="stage_accepted", receipt=receipt)
        except Exception:
            summary.update(status="runtime_failure", error="receipt rejected")
    if time.monotonic() >= deadline:
        summary["status"] = "time_out"
        summary.pop("receipt", None)
    return summary


def supervise_fake(*, intent, run_dir, python, timeout=900., rss_limit=16 * 1024**3,
                   interval=.5, sampler=control.sample_rss, command_factory=None):
    """One fake attempt, three isolated stages, one shared bounded deadline."""
    nifti.require_sealed_intent(intent)
    if (not isinstance(intent, nifti.NiftiSourceIntent) or os.name != "posix"
            or type(timeout) not in (int, float) or not 0 < timeout <= 900
            or type(rss_limit) is not int or not 0 < rss_limit <= 16 * 1024**3
            or type(interval) not in (int, float) or not 0 < interval <= .5):
        raise ValueError("invalid intent or expanded budget")
    python = control.absolute_python(python)
    root = control.approved_run_dir(run_dir, root=control.ARTIFACT_ROOT)
    root.mkdir(mode=0o700)
    start = time.monotonic()
    deadline = start + timeout
    summary = {"version": VERSION, "status": "blocked", "attempt_count": 1, "stages": [],
        "intent_sha256": intent.sha256, "timeout_seconds": timeout, "rss_stop_line_bytes": rss_limit,
        "sample_interval_seconds": interval, "rss_is_sampled_not_hard_cap": True,
        "mode": "fake", "scope": "research candidate requires review; no product admission"}
    previous = None
    prior_pgids = []
    with control.scoped_cancel_signals():
        try:
            for stage in ("prepare", "compute", "verify"):
                job = {"version": VERSION, "stage": stage, "nonce": uuid.uuid4().hex,
                    "python": python, "intent_sha256": intent.sha256, "code_sha256": _code_hashes(),
                    "mode": "fake", "previous": _json_digest(previous) if previous else None}
                result = _stage(job, root, intent, python, deadline, start, rss_limit, interval, sampler,
                                prior_pgids, command_factory)
                summary["stages"].append(result)
                if result["status"] != "stage_accepted":
                    summary["status"] = result["status"]
                    break
                prior_pgids.append(result["pgid"])
                previous = result["receipt"]
                if stage == "verify":
                    produced = summary["stages"][1]["receipt"]["result"]
                    verified = previous["result"]
                    if any(verified[key] != produced[key] for key in verified):
                        summary["status"] = "runtime_failure"
                    else:
                        summary["status"] = SUCCESS
        except KeyboardInterrupt:
            summary["status"] = "cancelled"
        except Exception as error:
            summary.update(status="blocked", error=type(error).__name__)
    if time.monotonic() >= deadline:
        summary["status"] = "time_out"
    summary["wall_seconds"] = time.monotonic() - start
    summary["overall_accepted"] = summary["status"] == SUCCESS
    _write_json(root / "supervisor.json", summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hidden-worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.hidden_worker is None:
        parser.error("no public case CLI")
    return _worker(args.hidden_worker)


if __name__ == "__main__":
    raise SystemExit(main())
