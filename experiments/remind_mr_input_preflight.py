"""Fixed eleven-case MR technical preparation; no model or sequence admission."""
import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

# Set before importing NumPy or any image library, including in isolated children.
for _name in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS',
              'VECLIB_MAXIMUM_THREADS', 'NUMEXPR_NUM_THREADS', 'ITK_GLOBAL_DEFAULT_NUMBER_OF_THREADS'):
    os.environ[_name] = '1'

from experiments import remind_mr_grid_evidence as evidence  # noqa: E402

ELIGIBLE = tuple(f'ReMIND-{i:03}' for i in (13, 15, 18, 20, 25, 28, 34, 37, 45, 50, 59))
HEADER_REPORT = 'Annotation_Projects/remind-grid-evidence-20261101/report-final.json'
HEADER_SHA = 'ee167658973c1a7b55cddf825b9c87ed0374497558947aa21a6adcdb52871874'
SEALED = {
    'Annotation_Projects/glioma-input-preflight-20261030/report.json': '02a4709807e410b46334ce12b7bc4eed0891b64f11bc29512b0945aa0762d0b4',
    'Annotation_Projects/glioma-input-preflight-20261030/ReMIND-008-header-addendum.json': '5737f3708af53778db517688a673f9a806c694c978ac881d954638a3eef61b02',
}
TIMEOUT = 120
RSS_LIMIT = 16 * 1024**3


def frozen_inputs(root):
    for name, pin in {**evidence.PINS, HEADER_REPORT: HEADER_SHA, **SEALED}.items():
        evidence.require(evidence.digest_file(evidence.local_file(root, name)) == pin, 'source_pin_mismatch')
    report = json.loads((root / HEADER_REPORT).read_text())
    return report


def validated_case(root, case):
    evidence.require(case in ELIGIBLE, 'case_not_authorized')
    report = frozen_inputs(root)
    card = next(c for c in report['cards'] if c['case'] == case)
    evidence.require(card['mr']['bounded_geometry'] and not card['runnable'], 'header_geometry_not_ready')
    base = root / 'Annotation_Projects/remind-glioma-batch15'
    manifest = json.loads((base / 'manifest.json').read_text())
    entry = next(c for c in manifest['cases'] if c['patient_id'] == case)
    item = next(s for s in entry['series'] if s['modality'] == 'MR')
    ledger = json.loads((base / 'transfer_ledger.json').read_text())['series'][item['series_instance_uid']]
    path = evidence.local_file(root, f'Annotation_Projects/remind-glioma-batch15/series-zips/{case}/MR.zip')
    headers, archive = evidence.archive_headers(path, item, ledger)
    actual = evidence.grid_card(headers, case, item)
    evidence.require(actual == card['mr'] and archive == card['archives']['MR'], 'header_identity_or_geometry_mismatch')
    return path, item, card


def prepare_pixels(files):
    """Observe the adapter's actual source array without changing its computation."""
    from unittest.mock import patch

    import numpy as np

    from study_data import SeriesVolume
    from vs_seg_t1_research_adapter import (
        prepare_research_dicom_bounded_input,
        restore_research_mask,
    )

    captured = {}
    original = SeriesVolume.from_datasets

    def observe(*args, **kwargs):
        sv = original(*args, **kwargs)
        captured.update(source_array_sha256=hashlib.sha256(sv.volume.tobytes()).hexdigest(),
                        source_dtype=str(sv.volume.dtype),
                        source_shape=list(sv.volume.shape),
                        source_min=float(sv.volume.min()), source_max=float(sv.volume.max()),
                        rescale_slope_missing=sum(not hasattr(d, 'RescaleSlope') for d in sv.datasets),
                        rescale_intercept_missing=sum(not hasattr(d, 'RescaleIntercept') for d in sv.datasets))
        return sv

    with patch.object(SeriesVolume, 'from_datasets', side_effect=observe):
        prepared = prepare_research_dicom_bounded_input(files)  # no reference SEG
    image = prepared.image_cxyz
    evidence.require(bool(np.isfinite(image).all()), 'prepared_nonfinite')
    # An off-centre 3x7x11 marker is independent of all patient pixels and SEG.
    marker = np.zeros(prepared.source_shape_native, dtype=np.uint8)
    sizes = tuple(min(n-1, k) for n, k in zip(marker.shape, (3, 7, 11), strict=True))
    marker[tuple(slice(1, 1+n) for n in sizes)] = 1
    transformed = marker.transpose(2, 1, 0).transpose(prepared.axis_permutation)
    for axis, flip in enumerate(prepared.axis_flips):
        if flip:
            transformed = np.flip(transformed, axis)
    evidence.require(np.array_equal(restore_research_mask(transformed, prepared), marker), 'marker_restore_mismatch')
    return {**captured, 'source_series_sha256': prepared.source_sha256,
            'prepared_array_sha256': prepared.prepared_array_sha256,
            'model_shape_cxyz': list(image.shape), 'axis_permutation': list(prepared.axis_permutation),
            'axis_flips': list(prepared.axis_flips), 'normalization_mean': prepared.normalization_mean,
            'normalization_std': prepared.normalization_std,
            'normalized_mean': float(image.mean()), 'normalized_std': float(image.std()),
            'marker_voxels': int(marker.sum()), 'actual_restore_bit_identical': True}


def child(root, case, work):
    # Internal diagnostic entry; supervisor supplies the permit after a valid RSS sample.
    from vs_seg_t1_research_adapter import ResearchInputRejected

    result = {'case': case, 'status': 'STOP_SOURCE', 'runnable': False,
              'sequence_qualification': 'UNVERIFIED', 'seg_pairing': 'UNVERIFIED'}
    try:
        archive, item, card = validated_case(root, case)
        deadline = time.monotonic() + TIMEOUT
        while not (work / 'permit').is_file():
            evidence.require(time.monotonic() < deadline, 'monitor_permit_missing')
            time.sleep(.02)
        extracted = work / 'mr'
        extracted.mkdir()
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                if not info.filename.lower().endswith('.dcm'):
                    continue
                evidence.require(Path(info.filename).name == info.filename, 'nonflat_mr_archive')
                with z.open(info) as src, (extracted / info.filename).open('xb') as dst:
                    shutil.copyfileobj(src, dst, 1024*1024)
        files = sorted(extracted.glob('*.dcm'))
        # Re-read extracted headers and verify all source identities before pixel decoding.
        import pydicom
        headers = [pydicom.dcmread(p, stop_before_pixels=True) for p in files]
        evidence.require(evidence.grid_card(headers, case, item) == card['mr'], 'extracted_header_mismatch')
        result['source_identity_sha256'] = card['mr']['identity']['identity_sha256']
        result['source_zip_sha256'] = card['archives']['MR']['zip_sha256']
        try:
            result['pixel_preparation_attempted'] = True
            result['input'] = prepare_pixels(files)
            result['status'] = 'PASS_TECHNICAL_INPUT_ONLY'
        except ResearchInputRejected as exc:
            result.update(status='FAILED_INPUT', failed_gates=list(exc.failed_gates))
    except Exception as exc:
        # Avoid raw identities/paths in receipts; a structural exception stops the batch.
        result.update(status='STOP_SOURCE', error_type=type(exc).__name__)
    with (work / 'result.json').open('x') as f:
        json.dump(result, f, allow_nan=False)
    return 0


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False


def group_rss(pgid):
    sample = subprocess.run(['/bin/ps', '-axo', 'pgid=,rss='], capture_output=True,
                            text=True, check=True, timeout=2)
    sizes = []
    for line in sample.stdout.splitlines():
        columns = line.split()
        evidence.require(len(columns) == 2, 'invalid_monitor_row')
        group, kib = map(int, columns)
        evidence.require(kib >= 0, 'invalid_monitor_rss')
        if group == pgid:
            sizes.append(kib * 1024)
    return sum(sizes) if sizes else None


def stop_group(proc):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if group_alive(proc.pid):
            os.killpg(proc.pid, sig)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            proc.poll()  # reap leader as well as checking descendants
            if proc.poll() is not None and not group_alive(proc.pid):
                return True
            time.sleep(.02)
    return False


def supervise(command, work, *, timeout=TIMEOUT, rss_limit=RSS_LIMIT):
    start = time.monotonic()
    outcome = {'status': 'STOP_MONITOR', 'sample_count': 0, 'peak_group_rss_bytes': 0,
               'child_launched': False, 'timeout_seconds': timeout, 'rss_stop_bytes': rss_limit,
               'monitor': 'sampled_process_group_not_hard_limit', 'cleanup_confirmed': False}
    proc = None
    try:
        evidence.require(group_rss(os.getpgrp()) is not None, 'monitor_preflight_missing')
        with (work / 'child.log').open('x') as log:
            proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    start_new_session=True, env=os.environ.copy())
            outcome['child_launched'] = True
            outcome['status'] = 'COMPLETED'
            while proc.poll() is None:
                if time.monotonic()-start >= timeout:
                    outcome['status'] = 'STOP_TIMEOUT'
                    break
                rss = group_rss(proc.pid)
                if rss is None:
                    if proc.poll() is not None:
                        break
                    raise RuntimeError('worker_group_missing')
                outcome['sample_count'] += 1
                outcome['peak_group_rss_bytes'] = max(outcome['peak_group_rss_bytes'], rss)
                if rss >= rss_limit:
                    outcome['status'] = 'STOP_RSS'
                    break
                if not (work / 'permit').exists():
                    (work / 'permit').touch(exist_ok=False)
                time.sleep(.1)
            if outcome['status'] == 'COMPLETED':
                if proc.returncode != 0:
                    outcome['status'] = 'STOP_CHILD_EXIT'
                elif group_alive(proc.pid):
                    outcome['status'] = 'STOP_DESCENDANTS'
    except Exception as exc:
        outcome.update(status='STOP_MONITOR', error_type=type(exc).__name__)
    finally:
        if proc is not None:
            try:
                outcome['cleanup_confirmed'] = stop_group(proc)
            except Exception:
                outcome['cleanup_confirmed'] = False
        else:
            outcome['cleanup_confirmed'] = True  # no child was launched
        if not outcome['cleanup_confirmed']:
            outcome['status'] = 'STOP_CLEANUP'
        outcome['elapsed_seconds'] = time.monotonic()-start
    return outcome


def run_batch(root, output):
    evidence.require(not output.exists() and not output.is_symlink(), 'output_exists')
    cards = [{'case': f'ReMIND-{i:03}', 'status': ('NOT_RUN_FROZEN' if i in (2, 10)
              else 'NOT_RUN_GEOMETRY_REJECTED' if i in (8, 22) else 'NOT_RUN_AFTER_STOP'),
              'runnable': False, 'seg_pairing': 'UNVERIFIED', 'sequence_qualification': 'UNVERIFIED'}
             for i in evidence.CASES]
    report = {'schema': 'remind-mr-technical-preflight-v1', 'cards': cards,
              'frozen_preflight': {'PASS': 1, 'FAILED': 1, 'NOT_RUN': 1, 'rerun': False},
              'scope': 'NO_FORWARD_TECHNICAL_INPUT_ONLY', 'stop_reason': None,
              'input_pins': {**evidence.PINS, HEADER_REPORT: HEADER_SHA, **SEALED},
              'runtime': {'python': sys.version.split()[0], 'threads': 1},
              'implementation_sha256': {name: evidence.digest_file(Path(__file__).resolve().parents[1]/name)
                  for name in ('experiments/remind_mr_input_preflight.py',
                               'experiments/remind_mr_grid_evidence.py', 'dicom_geometry.py',
                               'study_data.py', 'vs_seg_t1_research_adapter.py', 'vs_seg_t1_adapter.py')}}
    try:
        pinned = frozen_inputs(root)
        evidence.require(evidence.build_report(root) == pinned, 'source_header_report_mismatch')
        for card in cards:
            case = card['case']
            if case not in ELIGIBLE:
                continue
            work = Path(tempfile.mkdtemp(prefix='mr-input-', dir=output.parent))
            cmd = [sys.executable, str(Path(__file__).resolve()), '--child', case,
                   '--root', str(root), '--work', str(work)]
            outcome = supervise(cmd, work)
            card['resources'] = outcome
            try:
                if outcome['status'] == 'COMPLETED':
                    with (work / 'result.json').open() as f:
                        result = json.load(f)
                    evidence.require(result['case'] == case and result['status'] in
                                     ('PASS_TECHNICAL_INPUT_ONLY', 'FAILED_INPUT', 'STOP_SOURCE'), 'invalid_child_receipt')
                    card.update(result)
                else:
                    card['status'] = outcome['status']
            except Exception as exc:
                card.update(status='STOP_RECEIPT', error_type=type(exc).__name__)
            if outcome['cleanup_confirmed']:
                try:
                    # No arrays survive outside this monitored, now-stopped work directory.
                    shutil.rmtree(work)
                    card['temporary_files_removed'] = True
                except OSError:
                    card.update(status='STOP_CLEANUP', temporary_files_removed=False)
            if card['status'] not in ('PASS_TECHNICAL_INPUT_ONLY', 'FAILED_INPUT'):
                report['stop_reason'] = card['status']
                break
    except Exception as exc:
        report.update(stop_reason='STOP_SOURCE_OR_RECEIPT', error_type=type(exc).__name__)
    report['summary'] = {'denominator': len(cards), 'eligible': len(ELIGIBLE),
                         'runner_attempts': sum('resources' in c for c in cards),
                         'attempted': sum(c.get('pixel_preparation_attempted', False) for c in cards),
                         'status_counts': {s: sum(c['status'] == s for c in cards)
                                           for s in sorted({c['status'] for c in cards})}}
    with output.open('x') as f:
        json.dump(report, f, indent=2, allow_nan=False)
        f.write('\n')
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path)
    p.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    p.add_argument('--child', choices=ELIGIBLE, help=argparse.SUPPRESS)
    p.add_argument('--work', type=Path, help=argparse.SUPPRESS)
    args = p.parse_args()
    if args.child:
        return child(args.root.resolve(), args.child, args.work)
    p.error('--output is required') if args.output is None else None
    report = run_batch(args.root.resolve(), args.output)
    print(json.dumps(report['summary']))
    return 1 if report['stop_reason'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
