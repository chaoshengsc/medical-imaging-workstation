"""Subprocess/file tests use synthetic data and explicit injected RSS, no models."""
from __future__ import annotations

import copy
import json
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from experiments import raidionics_volume_worker_probe as probe

PYTHON = "/opt/miniconda3/envs/dicom_gui/bin/python"
SCRIPT = Path(probe.__file__)


def fake_command(mode, affected_stage="compute"):
    script = r'''
import json, os, pathlib, signal, subprocess, sys, time
sys.path.insert(0, sys.argv[3])
from experiments import raidionics_volume_worker_probe as p
path=pathlib.Path(sys.argv[1]); mode=sys.argv[2]
job=p.control.read_small_json(path); root=path.parent; stage=job['stage']
ready={'nonce':job['nonce'],'pid':os.getpid(),'pgid':os.getpgrp(),'stage':stage}
p.control.write_json_new(root/(stage+'-ready.json'), ready)
if sys.stdin.readline() != 'GO '+job['nonce']+'\n': raise SystemExit(8)
p.control.write_json_new(root/(stage+'-started.json'), ready)
if mode in ('hang','linger'):
 if mode=='linger':
  child=subprocess.Popen([sys.executable,'-c','import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(20)'])
  p.control.write_json_new(root/'child.json', {'pid':child.pid})
 time.sleep(20)
if mode=='crash': raise SystemExit(3)
result=p.receipt_base(job,path)
result.update(status='computed_fake_only' if stage=='compute' else 'verified_fake_only',cases=[{'case':c} for c in job['cases']])
if mode=='wrong_nonce': result['nonce']='forged'
if mode=='truncated': (root/(stage+'-result.json')).write_text('{')
elif mode!='missing': p.control.write_json_new(root/(stage+'-result.json'),result)
'''
    def factory(stage, path):
        if stage != affected_stage:
            return [PYTHON, str(SCRIPT), "--hidden-worker", str(path)]
        return [PYTHON, "-c", script, str(path), mode, str(SCRIPT.parents[1])]
    return factory


def after_real_compute(mode):
    """Modify an actual completed fake chain beforeproducerexit (self-consistentbad)."""
    script = r'''
import json,pathlib,sys
sys.path.insert(0,sys.argv[3])
from experiments import raidionics_volume_worker_probe as p
path=pathlib.Path(sys.argv[1]); mode=sys.argv[2]
status=p.worker(path)
if status: raise SystemExit(status)
job=p.control.read_small_json(path); root=path.parent
receipt=p.control.read_small_json(root/'compute-result.json')
if mode=='wrong_source': receipt['source_commit']='forged'
else:
 from experiments import raidionics_dicom_io_probe as io
 case=job['cases'][0]; artifacts=pathlib.Path(job['work_dir'])/case/'artifacts'
 candidate=artifacts/'candidate.nii'
 if mode=='missing_candidate': candidate.unlink()
 elif mode=='changed_candidate':
  data=bytearray(candidate.read_bytes());data[-1]^=1;candidate.write_bytes(data)
 elif mode=='expand':
  import nibabel as nib
  from scipy.ndimage import binary_dilation
  image=nib.load(candidate); mask=binary_dilation(image.get_fdata()>0).astype('uint8')
  io.save_nifti(candidate,mask,image.affine)
  manifest=p.control.read_small_json(artifacts/'provenance.json')
  manifest['artifacts']['candidate.nii']=io.file_hash(candidate)
  (artifacts/'provenance.json').write_text(json.dumps(manifest,indent=2)+'\n')
  receipt['cases'][0]=p.case_receipt(pathlib.Path(job['work_dir']),case)
(root/'compute-result.json').write_text(json.dumps(receipt))
'''
    return lambda stage, path: ([PYTHON, "-c", script, str(path), mode, str(SCRIPT.parents[1])]
                               if stage == "compute" else [PYTHON, str(SCRIPT), "--hidden-worker", str(path)])


class VolumeWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/private/tmp")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def run_probe(self, name="job", **kwargs):
        return probe.supervise(run_dir=self.root / name, python=PYTHON, timeout=5., interval=.01,
                               sampler=kwargs.pop("sampler", lambda pid, timeout: 1024), **kwargs)

    def assert_cleanup(self, result):
        for stage in result["stages"]:
            self.assertTrue(stage["cleanup"]["process_group_absent"], stage)
            self.assertTrue(stage["cleanup"]["leader_reaped"], stage)
            self.assertFalse(probe.control.group_exists(stage["pgid"]))

    def test_successful_actual_whole_file_chain_and_independent_subprocess_verifier(self):
        result = self.run_probe()
        self.assertEqual(result["status"], probe.SUCCESS, result)
        self.assertTrue(result["overall_accepted"])
        self.assertTrue(result["computation_accepted"])
        self.assertTrue(result["verification_accepted"])
        self.assertEqual(result["monitor_kind"], "injected_test_sampler")
        self.assertEqual(len({s["pgid"] for s in result["stages"]}), 2)
        for stage in result["stages"]:
            self.assertTrue(stage["go_sent"])
            self.assertGreaterEqual(stage["rss_sample_count"], 2)
            self.assertEqual(stage["receipt"]["thread_env"], probe.THREAD_ENV)
            self.assertEqual(stage["receipt"]["model_session_count"], 0)
            self.assertEqual([r["case"] for r in stage["receipt"]["cases"]], list(probe.CASES))
        self.assert_cleanup(result)

    def test_missing_monitor_before_go_and_after_go_fail_closed(self):
        for after_go in (False, True):
            name = "after" if after_go else "before"
            def sampler(pid, timeout, after_go=after_go, name=name):
                if not after_go or (self.root / name / "compute-started.json").exists():
                    raise RuntimeError("injected missing monitor")
                return 1024
            result = self.run_probe(name, sampler=sampler)
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(result["stages"][0]["go_sent"], after_go)
            self.assertFalse(result["overall_accepted"])
            self.assert_cleanup(result)
            if not after_go:
                self.assertFalse((self.root / name / "work").exists())

    def test_sample_at_rss_line_before_and_after_go_stops(self):
        for after_go in (False, True):
            name = "rss-after" if after_go else "rss-before"
            def sampler(pid, timeout, after_go=after_go, name=name):
                return 2048 if not after_go or (self.root / name / "compute-started.json").exists() else 1024
            result = self.run_probe(name, rss_limit=2048, sampler=sampler)
            self.assertEqual(result["status"], "resource_limited")
            self.assertEqual(result["stages"][0]["go_sent"], after_go)
            self.assert_cleanup(result)

    def test_timeout_in_compute_and_validation_stages_never_accepts_late_work(self):
        for stage in ("compute", "verify"):
            name = "timeout-" + stage
            result = probe.supervise(run_dir=self.root / name, python=PYTHON, cases=("axial",), timeout=.8,
                                     interval=.01, sampler=lambda pid, timeout: 1024, command_factory=fake_command("hang", stage))
            self.assertEqual(result["status"], "time_out", result)
            self.assertFalse(result["overall_accepted"])
            self.assertEqual(result["computation_accepted"], stage == "verify")
            self.assert_cleanup(result)

    def test_crash_partial_truncated_and_wrong_nonce_receipts_rejected(self):
        for mode in ("crash", "partial", "missing", "truncated", "wrong_nonce"):
            result = self.run_probe(mode, cases=("axial",), command_factory=fake_command(mode))
            self.assertEqual(result["status"], "runtime_failure", result)
            self.assertFalse(result["overall_accepted"])
            self.assertEqual(len(result["stages"]), 1)
            self.assert_cleanup(result)

    def test_actual_disk_candidate_incomplete_changed_wrong_source_and_symmetric_expansion_rejected(self):
        for mode in ("wrong_source", "missing_candidate", "changed_candidate", "expand"):
            result = self.run_probe(mode, cases=("oblique",), command_factory=after_real_compute(mode))
            self.assertEqual(result["status"], "runtime_failure", result)
            self.assertFalse(result["overall_accepted"])
            if mode != "wrong_source":
                self.assertTrue(result["computation_accepted"])
                failure = json.loads((self.root / mode / "verify-failure.json").read_text())
                if mode == "expand":
                    self.assertIn("synthetic expected marker support mismatch", failure["error"])
            self.assert_cleanup(result)

    def test_lingering_descendant_cleanup_after_timeout(self):
        result = probe.supervise(run_dir=self.root / "linger", python=PYTHON, cases=("axial",), timeout=.4,
                                 interval=.01, sampler=lambda pid, timeout: 1024, command_factory=fake_command("linger"))
        self.assertEqual(result["status"], "time_out")
        self.assertTrue((self.root / "linger" / "child.json").exists())
        self.assert_cleanup(result)

    def test_actual_sigterm_and_sigint_cancel_supervisor_and_reap_group(self):
        script = '''import pathlib,sys
sys.path.insert(0,sys.argv[2])
from experiments import raidionics_volume_worker_probe as p
from tests.test_raidionics_volume_worker_probe import fake_command
p.supervise(run_dir=pathlib.Path(sys.argv[1]),python=sys.executable,cases=('axial',),timeout=5,interval=.01,sampler=lambda pid,timeout:1024,command_factory=fake_command('hang'))
'''
        for sig in (signal.SIGTERM, signal.SIGINT):
            directory = self.root / ("cancel-" + str(int(sig)))
            process = subprocess.Popen([PYTHON, "-c", script, str(directory), str(SCRIPT.parents[1])], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                deadline = time.monotonic() + 3
                while not (directory / "compute-started.json").exists() and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertTrue((directory / "compute-started.json").exists())
                process.send_signal(sig)
                stdout, stderr = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 0, stdout + stderr)
                result = json.loads((directory / "supervisor.json").read_text())
                self.assertEqual(result["status"], "cancelled")
                self.assert_cleanup(result)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()

    def test_missing_go_and_invalid_basic_job_never_enter_scientific_work(self):
        root = self.root / "pre-go"
        root.mkdir()
        path = root / "compute-job.json"
        base = {"stage": "compute", "nonce": "a" * 32, "work_dir": str(root / "work")}
        probe.control.write_json_new(path, base)
        run = subprocess.run([PYTHON, str(SCRIPT), "--hidden-worker", str(path)], input="", capture_output=True, text=True)
        self.assertEqual(run.returncode, 2)
        self.assertFalse((root / "compute-started.json").exists())
        self.assertFalse((root / "work").exists())
        for field, value in (("stage", "../unsafe"), ("nonce", "wrong"), ("work_dir", str(self.root))):
            other = self.root / ("invalid-" + field)
            other.mkdir()
            bad = dict(base, work_dir=str(other / "work"))
            bad[field] = value
            job = other / "compute-job.json"
            probe.control.write_json_new(job, bad)
            self.assertEqual(probe.worker(job), 2)
            self.assertEqual(set(p.name for p in other.iterdir()), {"compute-job.json"})

    def test_old_directory_and_unsupported_mode_budget_preserve_evidence(self):
        existing = self.root / "old"
        existing.mkdir()
        report = existing / "supervisor.json"
        report.write_bytes(b"old evidence\n")
        with self.assertRaises(FileExistsError):
            probe.supervise(run_dir=existing, python=PYTHON)
        self.assertEqual(report.read_bytes(), b"old evidence\n")
        for kwargs in ({"timeout": 901}, {"rss_limit": 17 * 1024**3}, {"mode": "real"}, {"cases": ("patient",)}):
            with self.assertRaises(ValueError):
                probe.supervise(run_dir=self.root / "no-job", python=PYTHON, **kwargs)
        self.assertFalse((self.root / "no-job").exists())

    def test_receipt_boolean_pid_and_junk_or_missing_case_fields_reject(self):
        good = self.run_probe(cases=("axial",))
        stage = good["stages"][0]
        job_path = self.root / "job" / "compute-job.json"
        job = probe.control.read_small_json(job_path)
        receipt = stage["receipt"]
        mutants = []
        for key, value in (("worker_pid", True), ("real_forward_count", False), ("source_commit", "wrong")):
            bad = copy.deepcopy(receipt); bad[key] = value; mutants.append(bad)
        for cases in ([{"case": "axial"}], receipt["cases"] + [None]):
            bad = copy.deepcopy(receipt); bad["cases"] = cases; mutants.append(bad)
        for bad in mutants:
            with self.assertRaises(ValueError):
                probe.check_receipt(bad, job, stage["pgid"], probe.sha_file(job_path))


if __name__ == "__main__":
    unittest.main()
