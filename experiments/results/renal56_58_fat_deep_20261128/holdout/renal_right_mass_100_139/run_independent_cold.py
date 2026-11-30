"""Cold evaluation of a preregistered two-patient cohort after the owner's signed release."""
import argparse
import ast
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

SCRIPTS = Path(__file__).resolve().parents[1]
ROOT = SCRIPTS.parents[3]
CACHE = ROOT / "experiments/.seg3d_cache/renal56_58_fat_deep_20261128/holdout"
sys.path.insert(0, str(SCRIPTS))
from frozen_import import sha256

COHORTS = {
    "renal_right_mass_100_139": ("right upper-pole bulky tumor", ("case_00109", "case_00114")),
    "renal_general_from_115": ("general upper-pole tumor", ("case_00122", "case_00144")),
}


def data(path):
    return json.loads(Path(path).read_text())


def verified(path, digest):
    assert len(digest) == 64 and sha256(path) == digest, path


def score(cache, package, release_path, out, variant):
    # Preserve the existing product entry point. The existing tracing wrapper also
    # records calls into uniquely named helpers newly added anywhere in the issued package.
    from collections import Counter
    from frozen_repair_import import FUNCTIONS
    from score_renal_repairs import main as score_primary

    release = data(release_path)
    extra = set(release["packages"][variant]) - set(release["packages"]["baseline"])
    all_functions = {}
    for key in release["packages"][variant]:
        path = Path(package) / key
        verified(path, release["packages"][variant][key])
        if Path(key).name.startswith("renal_"):
            tree = ast.parse(path.read_text())
            all_functions[key] = [x.name for x in tree.body if isinstance(x, ast.FunctionDef)]
    occurrences = Counter(name for names in all_functions.values() for name in names)
    for key in sorted(extra):
        for name in all_functions.get(key, ()):
            if occurrences[name] == 1:
                FUNCTIONS.setdefault(name, Path(key).stem)
    import csv
    import score_renal_repairs as scorer
    standard_observer = scorer.observe_evidence
    texture_rows = []
    has_texture = "workstation_ui/renal_terminal_texture.py" in release["packages"][variant]

    def observed(tracking):
        evidence = standard_observer(tracking)
        fusion = tracking.fuse_renal_arrays
        propose = tracking.propose_renal_with_reference

        def record_fusion(*args, **kwargs):
            out, info = fusion(*args, **kwargs)
            texture = tuple(info.get("ct_terminal_texture_optional_z0", ()))
            called = evidence.get("observed_calls", {}).get("terminal_texture_additions", 0)
            if "ct_terminal_texture_optional_z0" in info:
                assert has_texture and called == 1
            evidence["texture_checked"] = (called, texture)
            return out, info

        def record_proposal(*args, **kwargs):
            result = propose(*args, **kwargs)
            calls, texture = evidence.get("texture_checked", (0, ()))
            optional = {k for k, plane in result.optional_cap_planes if plane.any()}
            assert set(texture) <= optional and all(not result.mask[k].any() for k in texture)
            texture_rows.append((calls, " ".join(str(k + 1) for k in texture)))
            return result

        tracking.fuse_renal_arrays = record_fusion
        tracking.propose_renal_with_reference = record_proposal
        return evidence

    scorer.observe_evidence = observed
    sys.argv = [str(SCRIPTS / "score_renal_repairs.py"), cache, package, release_path, out, variant]
    score_primary()
    with (Path(out) / f"renal_{variant}_branch.csv").open() as f:
        origins = list(csv.DictReader(f))
    assert len(origins) == len(texture_rows)
    with (Path(out) / f"renal_{variant}_texture.csv").open("x", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["case", "side", "seed_fraction", "seed_1based", "verified_calls", "texture_optional_source_1based"])
        for origin, (calls, indices) in zip(origins, texture_rows, strict=True):
            writer.writerow([origin[k] for k in ("case", "side", "seed_fraction", "seed_1based")] + [calls, indices])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cohort", choices=COHORTS)
    parser.add_argument("candidate_package", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("manifest_sha256")
    parser.add_argument("--passed-retest", metavar=("FILE", "SHA256"), action="append", nargs=2, required=True)
    args = parser.parse_args()
    verified(args.manifest, args.manifest_sha256)
    for file, digest in args.passed_retest:
        verified(Path(file), digest)

    cohort, cases = COHORTS[args.cohort]
    inputs = SCRIPTS / args.cohort
    cache = CACHE / args.cohort
    pre = inputs / "before_release_manifest.json"
    locked = data(pre)
    assert locked["prepared"] and locked["no_scores"]
    for file, digest in locked["source_and_reference_sha256"].items():
        verified(inputs / file, digest)
    assert data(inputs / "renal_label_selection.json")["eligible_patients"] == list(cases)
    assert [x["case"] for x in data(cache / "kidney_preflight.json")] == list(cases)
    for entry in data(inputs / "fixed_model_cache.json"):
        verified(cache / "model_cache" / (entry["case"] + ".npz"), entry["npz_sha256"])

    candidate = data(args.manifest)["files"]
    baseline = data(SCRIPTS / "preregistration.json")["baseline_signed_files"]
    for package, files in [(CACHE / "baseline", baseline), (args.candidate_package, candidate)]:
        for file, digest in files.items():
            verified(package / file, digest)
        assert set(files) == {str(f.relative_to(package)) for f in (package / "workstation_ui").glob("*.py")}
    # Each cohort has its own baseline bitmap directory, created by its first run only.
    assert not (cache / "renal_mask_scratch").exists()
    out = inputs / "independent_cold"
    out.mkdir(exist_ok=False)
    shutil.copyfile(inputs / "renal_label_selection.json", out / "renal_label_selection.json")
    release_path = out / "renal_release.json"
    release = dict(modality="renal", old_case_retest_complete=True, stage=cohort,
                   patients=list(cases), preregistration_sha256=sha256(pre),
                   passed_retest_sha256={str(Path(f).resolve().relative_to(ROOT)): digest for f, digest in args.passed_retest},
                   manifest_sha256=args.manifest_sha256, packages=dict(baseline=baseline, candidate=candidate))
    with release_path.open("x") as f:
        json.dump(release, f, indent=2)
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")

    def run(script, *args):
        subprocess.run([sys.executable, "-B", str(script), *map(str, args)], env=env, cwd=ROOT, check=True)

    for variant, package in [("baseline", CACHE / "baseline"), ("candidate", args.candidate_package.resolve())]:
        run(Path(__file__).resolve(), "--score", cache, package, release_path, out, variant)
    run(SCRIPTS / "summarize_target_renal.py", out)
    run(SCRIPTS / "summarize_retested_patients.py", out)
    run(SCRIPTS / "check_midpoint_sidecars.py", cache, out)
    run(SCRIPTS / "compare_tumor_delineations.py", cache, inputs, out)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--score"]:
        score(*sys.argv[2:])
    else:
        main()
