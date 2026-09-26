"""Synthetic Classic MR / NIfTI disk roundtrip, research-only fake pipeline.

No external DICOM directory is accepted. All DICOM files are generated here and
freshly decoded. --io-only uses an explicit analytic fake and needs no source
cache; the default runs the hash-pinned source subset with a pointwise fake.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import itertools
import json
import sys
from pathlib import Path

# Direct script invocation also needs the existing product's root modules.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import nibabel as nib
import numpy as np
import pydicom
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage

from experiments import raidionics_pipeline_probe as pipeline
from study_data import SeriesVolume, is_supported_classic_image

SHAPE_XYZ = (32, 37, 29)
AFFINE_ATOL_MM = 1e-5
WORLD_ATOL_MM = 5e-4
VERSION = "synthetic-dicom-nifti-source-v1"
CASES = ("axial", "anisotropic", "oblique")
NEGATIVES = ("rescale_nonidentity", "rescale_missing", "rescale_nonfinite", "mixed_study", "mixed_series",
             "invalid_geometry", "irregular_geometry", "constant", "zero", "postclip_degenerate",
             "alternate_lut", "realworld_mapping",
             "tamper", "cross_source", "copied_sidecar", "wrong_affine", "contradictory_forms",
             "scaling", "units", "nonbinary", "missing_file")
REGIONS = ((7, 10, 8, 11, 6, 9), (16, 20, 12, 16, 10, 14), (11, 16, 22, 27, 17, 22))


def digest_json(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def spec(case):
    spacing = (1.0, 1.0, 1.0) if case == "axial" else (1.4, 1.8, 2.2)
    angle = np.deg2rad(23) if case == "oblique" else 0
    # Rotation aroundX yields nonzero patientY component alongslice; orthogonal.
    row = np.array((1., 0., 0.))
    column = np.array((0., np.cos(angle), np.sin(angle)))
    normal = np.array((0., -np.sin(angle), np.cos(angle)))
    origin = (41.123, -73.456, 19.789) if case == "oblique" else (41., -73., 19.)
    return spacing, row, column, normal, np.array(origin)


def expected_grid(case):
    """Scalar coordinate expectation, independent of DICOM sorting/decoding."""
    raw = np.empty(tuple(reversed(SHAPE_XYZ)), dtype=np.float32)
    markers = np.zeros(SHAPE_XYZ, dtype=np.uint8)
    for z, y, x in np.ndindex(raw.shape):
        value = 400 + 3 * x + 2 * y + z if 3 <= x < 27 and 4 <= y < 30 and 2 <= z < 25 else 0
        for index, (x0, x1, y0, y1, z0, z1) in enumerate(REGIONS, 1):
            if x0 <= x < x1 and y0 <= y < y1 and z0 <= z < z1:
                value = 1000 + x + y + z
                markers[x, y, z] = index
        raw[z, y, x] = value
    spacing, row, column, normal, origin = spec(case)
    affine = np.eye(4)
    affine[:3, :3] = np.column_stack((row * spacing[0], column * spacing[1], normal * spacing[2]))
    affine[:3, 3] = origin
    return raw, markers, affine


def write_fixture(directory, case, bad=None, variant=0):
    """Vectorized pixel producer; files/InstanceNumber intentionally oppose geometry."""
    directory.mkdir(parents=True, exist_ok=False)
    x, y, z = np.indices(SHAPE_XYZ)
    foreground = (x >= 3) & (x < 27) & (y >= 4) & (y < 30) & (z >= 2) & (z < 25)
    pixels = np.where(foreground, 400 + 3 * x + 2 * y + z, 0).astype(np.int16)
    for x0, x1, y0, y1, z0, z1 in REGIONS:
        region = (x >= x0) & (x < x1) & (y >= y0) & (y < y1) & (z >= z0) & (z < z1)
        pixels[region] = (1000 + x + y + z)[region]
    if bad in ("constant", "zero", "postclip_degenerate"):
        pixels.fill(0 if bad == "zero" else 7)
        if bad == "postclip_degenerate":
            pixels[0, 0, 0] = 8  # lone outlier disappears at fixed99.995 percentile.
    spacing, row, column, normal, origin = spec(case)
    base = f"1.2.826.0.1.3680043.10.543.20260926.{CASES.index(case) + 1}.{variant + 1}"
    paths = []
    for k in range(SHAPE_XYZ[2]):
        sop = base + f".3.{k + 1}"
        meta = FileMetaDataset()
        meta.MediaStorageSOPClassUID = MRImageStorage
        meta.MediaStorageSOPInstanceUID = sop
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
        meta.ImplementationClassUID = "1.2.826.0.1.3680043.10.543.1"
        path = directory / f"scrambled-{(k * 11) % SHAPE_XYZ[2]:03d}.dcm"
        ds = FileDataset(str(path), {}, file_meta=meta, preamble=b"\0" * 128)
        ds.SOPClassUID, ds.SOPInstanceUID = MRImageStorage, sop
        ds.StudyInstanceUID, ds.SeriesInstanceUID = base + ".1", base + ".2"
        ds.Modality, ds.SeriesDescription = "MR", "SYNTHETIC ONLY; sequence role not inferred"
        ds.PatientName, ds.PatientID = "SYNTHETIC^PROBE", "SYNTHETIC-NONPATIENT"
        ds.InstanceNumber = SHAPE_XYZ[2] - k
        ds.Rows, ds.Columns = SHAPE_XYZ[1], SHAPE_XYZ[0]
        ds.ImageOrientationPatient = [float(v) for v in np.r_[row, column]]
        ds.ImagePositionPatient = [float(v) for v in origin + normal * spacing[2] * k]
        ds.PixelSpacing = [spacing[1], spacing[0]]
        ds.SliceThickness = spacing[2]
        ds.RescaleSlope, ds.RescaleIntercept = 1, 0
        ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
        ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 16, 16, 15, 1
        ds.PixelData = np.ascontiguousarray(pixels[:, :, k].T, dtype="<i2").tobytes()
        if k == 4:
            if bad == "rescale_nonidentity":
                ds.RescaleSlope = 2
            elif bad == "rescale_missing":
                del ds.RescaleIntercept
            elif bad == "rescale_nonfinite":
                ds.RescaleSlope = "nan"
            elif bad == "alternate_lut":
                ds.ModalityLUTSequence = []
            elif bad == "realworld_mapping":
                ds.RealWorldValueMappingSequence = []
            elif bad == "mixed_study":
                ds.StudyInstanceUID = base + ".99"
            elif bad == "mixed_series":
                ds.SeriesInstanceUID = base + ".99"
            elif bad == "invalid_geometry":
                ds.ImageOrientationPatient = [1, 0, 0, .2, 1, 0]
            elif bad == "irregular_geometry":
                ds.ImagePositionPatient = [float(v) for v in origin + normal * spacing[2] * (k + .25)]
        ds.save_as(path, enforce_file_format=True)
        paths.append(path)
    return list(reversed(sorted(paths)))


def load_source(paths):
    # Only generated fixturepaths are passedby callers; never scanpatientfolders.
    datasets = [pydicom.dcmread(path) for path in paths]
    rescale = []
    for ds in datasets:
        if not is_supported_classic_image(ds) or str(ds.Modality) != "MR":
            raise ValueError("research subset requires Classic single-frame MR")
        if hasattr(ds, "ModalityLUTSequence") or hasattr(ds, "RealWorldValueMappingSequence"):
            raise ValueError("alternate intensity transform outside identity MR subset")
        try:
            pair = [float(ds.RescaleSlope), float(ds.RescaleIntercept)]
        except (AttributeError, TypeError, ValueError) as error:
            raise ValueError("missing or invalid identity MR rescale") from error
        if not np.isfinite(pair).all() or pair != [1., 0.]:
            raise ValueError("nonfinite or nonidentity MR rescale")
        rescale.append({"sop": str(ds.SOPInstanceUID), "rescale": pair})
    source = SeriesVolume.from_datasets(datasets)
    if not source.source_binding:
        raise ValueError("mixed or missing DICOM source identity")
    if not source.geometry_binding or source.affine is None:
        raise ValueError("invalid or irregular DICOM geometry")
    pipeline.validate_affine(source.affine)
    if source.intensity_unit != "stored":
        raise ValueError("Classic MR stored intensity required")
    if np.ptp(source.volume) == 0:
        raise ValueError("constant or zero source intensity")
    nonnegative = np.maximum(source.volume, 0)
    clipped_guard = np.minimum(nonnegative, np.percentile(nonnegative, 99.995))
    if np.ptp(clipped_guard) <= 0:
        raise ValueError("degenerate post-clipping intensity")
    return source, digest_json(sorted(rescale, key=lambda r: r["sop"]))


def source_oracle(source, case):
    expected, markers, affine = expected_grid(case)
    if len(source.datasets) != SHAPE_XYZ[2]:
        raise ValueError("full synthetic SOP set required")
    if not np.array_equal(source.volume, expected):
        raise ValueError("DICOM decoded voxel/order mismatch")
    if not np.allclose(source.affine, affine, atol=1e-7, rtol=0):
        raise ValueError("DICOM full affine mismatch")
    spacing, row, column, normal, origin = spec(case)
    landmarks = []
    for x, y, z in ((0, 0, 0), (31, 36, 28), (8, 9, 7)):
        expected_world = origin + row * spacing[0] * x + column * spacing[1] * y + normal * spacing[2] * z
        observed_world = source.affine @ [x, y, z, 1]
        error = float(np.max(np.abs(expected_world - observed_world[:3])))
        if error > 1e-7:
            raise ValueError("DICOM physical landmark mismatch")
        landmarks.append({"xyz": [x, y, z], "lps_mm": observed_world[:3].tolist(), "max_error_mm": error})
    return markers, {"voxel_exact": True, "full_affine": affine.tolist(), "landmarks": landmarks}


def save_nifti(path, data, affine):
    image = nib.Nifti1Image(np.array(data, copy=True), affine)
    image.header.set_xyzt_units("mm")
    image.header.set_slope_inter(1, 0)
    image.set_qform(affine, code=1)
    image.set_sform(affine, code=1)
    nib.save(image, path)


def fresh_nifti(path, expected_shape, expected_dtype, expected_affine, expected_values=None, binary=False):
    """Fresh disk proxy, both forms, units, unscaled storage and loaded values."""
    if not path.is_file():
        raise ValueError("missing NIfTI artifact")
    image = nib.load(path, mmap=False)
    if image.shape != tuple(expected_shape) or image.get_data_dtype() != np.dtype(expected_dtype):
        raise ValueError("NIfTI shape or storage dtype mismatch")
    if image.header.get_xyzt_units()[0] != "mm":
        raise ValueError("NIfTI spatial units must be mm")
    qform, qcode = image.get_qform(coded=True)
    sform, scode = image.get_sform(coded=True)
    if qcode != 1 or scode != 1 or not np.allclose(qform, sform, atol=AFFINE_ATOL_MM, rtol=0):
        raise ValueError("NIfTI contradictory or missing qform/sform")
    for affine in (qform, sform, image.affine):
        if not np.allclose(affine, expected_affine, atol=AFFINE_ATOL_MM, rtol=0):
            raise ValueError("NIfTI full RAS affine mismatch")
    for point in itertools.product(*[(0, n - 1) for n in expected_shape]):
        voxel = np.array((*point, 1))
        if np.max(np.abs((image.affine - expected_affine) @ voxel)) > WORLD_ATOL_MM:
            raise ValueError("NIfTI world landmark serialization mismatch")
    if image.dataobj.slope != 1 or image.dataobj.inter != 0:
        raise ValueError("NIfTI scaling must be identity")
    raw = image.dataobj.get_unscaled()
    loaded = image.get_fdata(dtype=np.float32)
    if not np.isfinite(loaded).all() or not np.array_equal(raw, loaded):
        raise ValueError("NIfTI loaded/scaled values mismatch")
    if expected_values is not None and not np.array_equal(loaded, expected_values):
        raise ValueError("NIfTI serialized voxel/axis values mismatch")
    if binary and not np.isin(loaded, (0, 1)).all():
        raise ValueError("NIfTI candidate must be binary")
    return image, np.array(raw, copy=True)


def provenance(source, rescale_digest, paths, source_scope):
    return {"schema": VERSION, "source_binding": copy.deepcopy(source.source_binding),
            "geometry_binding": copy.deepcopy(source.geometry_binding), "identity_rescale_digest": rescale_digest,
            "dicom_files": [{"name": p.name, "sha256": file_hash(p)} for p in sorted(paths)],
            "source_volume_digest": pipeline.source_binding(source.volume, source.affine, source.source_binding["digest"]),
            "role": "synthetic declared research task; no T1-CE classifier", "pipeline_scope": source_scope,
            "config": vars(pipeline.config()), "bridge_version": pipeline.BRIDGE_VERSION,
            "preprocessing_contract": {"crop": "minimum", "spacing_mm": [1, 1, 1], "interpolation_order": 1,
                                       "MRI_negative_values": "clip_to_zero", "percentile": [0, 99.995],
                                       "normalization": "default_minmax", "swap": False,
                                       "inverse_method_argument": "thresholding", "inverse_order": "resample_first"},
            "threshold": .5, "foreground_channel": 1, "fake_mapping": "clip((normalized-.5)/.5,0,1)",
            "affine_serialization_atol_mm": AFFINE_ATOL_MM, "world_serialization_atol_mm": WORLD_ATOL_MM}


def process_input(image, functions):
    before = image.get_fdata().copy()
    foreground, bbox = functions["crop_background_minimum"](image)
    crop_mutated_cache = not np.array_equal(image.get_fdata(), before)
    resampled = functions["NibabelResampler"](target_voxel_size=(1, 1, 1), order=1).resample(foreground)
    raw = resampled.get_fdata()
    clipped = functions["intensity_clipping"](raw, pipeline.config())
    if not np.isfinite(clipped).all() or np.ptp(clipped) <= 0:
        raise ValueError("degenerate post-clipping intensity")
    normalized = functions["intensity_normalization"](clipped, pipeline.config())
    if not np.isfinite(normalized).all() or np.ptp(normalized) <= 0:
        raise ValueError("degenerate normalized intensity")
    calls = []

    class PointwiseFake:
        def run(self, outputs, feeds):
            block = feeds["input"]
            if outputs is not None or set(feeds) != {"input"} or block.shape != (1,) + pipeline.PATCH + (1,):
                raise ValueError("fixed fake patch protocol mismatch")
            calls.append(list(block.shape))
            score = np.clip((block[..., 0] - .5) / .5, 0, 1)
            result = np.stack((1 - score, score), axis=-1).astype(np.float32)
            return [result, np.full_like(result, .99)]

    result = functions["__run_predictions_patch"](normalized[None, ..., None], PointwiseFake(), pipeline.config())
    if np.any(result == -100) or not np.isfinite(result).all():
        raise ValueError("source patch uncovered or nonfinite")
    inverse = functions["__resample_predictions"](result, 2, bbox, image, foreground, resampled,
                                                  "thresholding", "resample_first", False, "cpu")
    mask = (inverse[..., 1] >= .5).astype(np.uint8)
    fixed = functions["ensure_orthonormal_direction"](nib.Nifti1Image(mask, image.affine))
    return fixed.get_fdata().astype(np.uint8), fixed.affine, {"crop_bbox": list(bbox),
            "crop_cache_mutated": crop_mutated_cache, "fake_calls": calls,
            "manual_threshold": "channel1>=0.5", "postclip_range": [float(clipped.min()), float(clipped.max())]}


def build_artifacts(directory, paths, case, functions=None, source_scope=None):
    source, rescale = load_source(paths)
    markers, dicom_oracle = source_oracle(source, case)
    bridge = pipeline.prepare_bridge(source.volume, source.affine, source.source_binding["digest"])
    request = provenance(source, rescale, paths, source_scope or "analytic-IO-only-no-source-execution")
    request_digest = digest_json(request)
    artifacts = directory / "artifacts"
    artifacts.mkdir()
    input_path, mask_path = artifacts / "input.nii", artifacts / "candidate.nii"
    save_nifti(input_path, bridge["array_xyz"].astype(np.float32), bridge["affine_ras"])
    image, loaded = fresh_nifti(input_path, bridge["array_xyz"].shape, np.float32,
                               bridge["affine_ras"], bridge["array_xyz"])
    source_before = pipeline.source_binding(source.volume, source.affine, source.source_binding["digest"])
    if functions:
        mask, affine, processing = process_input(image, functions)
    else:
        # Explicit fast IO control: analytic signal fromfreshdiskinput, noASTsource.
        clipped = np.clip(np.maximum(loaded, 0), 0, np.percentile(np.maximum(loaded, 0), 99.995))
        if np.ptp(clipped) <= 0:
            raise ValueError("degenerate post-clipping intensity")
        normalized = (clipped - clipped.min()) / np.ptp(clipped)
        mask = (np.clip((normalized - .5) / .5, 0, 1) >= .5).astype(np.uint8)
        affine, processing = image.affine, {"fake_calls": [], "scope": "analytic IO-only control"}
    if source_before != pipeline.source_binding(source.volume, source.affine, source.source_binding["digest"]):
        raise ValueError("original immutable source changed")
    save_nifti(mask_path, mask, affine)
    fresh_nifti(mask_path, mask.shape, np.uint8, bridge["affine_ras"], mask, binary=True)
    trusted = {"request": request, "request_digest": request_digest,
               "artifacts": {"input.nii": file_hash(input_path), "candidate.nii": file_hash(mask_path)}}
    (artifacts / "provenance.json").write_text(json.dumps(trusted, indent=2) + "\n")
    return trusted, {"dicom": dicom_oracle, "processing": processing, "source_digest_unchanged": True,
                     "source_shape_zyx": list(source.volume.shape), "source_affine_lps": source.affine.tolist()}, markers


def validate_artifacts(artifacts, paths, case, trusted, markers, source_scope=None):
    source, rescale = load_source(paths)  # Re-dcmread/decode and bindcurrentdisk source.
    current = provenance(source, rescale, paths, source_scope or "analytic-IO-only-no-source-execution")
    if digest_json(current) != trusted["request_digest"] or current != trusted["request"]:
        raise ValueError("current source/request/provenance mismatch")
    sidecar_path = artifacts / "provenance.json"
    if not sidecar_path.is_file():
        raise ValueError("missing provenance sidecar")
    sidecar = json.loads(sidecar_path.read_text())
    if sidecar != trusted:
        raise ValueError("copied or tampered provenance sidecar")
    bridge = pipeline.prepare_bridge(source.volume, source.affine, source.source_binding["digest"])
    _, _ = fresh_nifti(artifacts / "input.nii", bridge["array_xyz"].shape, np.float32,
                       bridge["affine_ras"], bridge["array_xyz"])
    mask_image, mask = fresh_nifti(artifacts / "candidate.nii", bridge["array_xyz"].shape, np.uint8,
                                  bridge["affine_ras"], binary=True)
    for name, expected in trusted["artifacts"].items():
        if file_hash(artifacts / name) != expected:
            raise ValueError("NIfTI bytes hash mismatch: " + name)
    # Serialization tolerance checkedabove; useoriginal fullaffine forlosslessbridge.
    restored, lps = pipeline.restore_bridge(mask, bridge["affine_ras"], bridge, source.volume,
                                          source.affine, source.source_binding["digest"], bridge["binding"])
    expected_ras = pipeline.LPS_RAS @ expected_grid(case)[2]
    oracle = pipeline.geometry.grid_oracle(markers, expected_ras, restored.transpose(2, 1, 0),
                                          pipeline.LPS_RAS @ lps, exact=case == "axial")
    if not oracle["accepted"]:
        raise ValueError("candidate source-grid oracle: " + ",".join(oracle["errors"]))
    return {"accepted": True, "request_digest": trusted["request_digest"], "reloaded_input_and_mask": True,
            "bytes_sha256": trusted["artifacts"], "geometry": oracle,
            "fresh_mask_ras_affine": mask_image.affine.tolist(), "serialization_atol_mm": AFFINE_ATOL_MM,
            "world_serialization_atol_mm": WORLD_ATOL_MM,
            "fresh_mask_affine_max_delta_mm": float(np.max(np.abs(mask_image.affine - bridge["affine_ras"]))),
            "inverse_affine_policy": "after full disk forms/units/world validation, use exact original source affine for bridge inverse"}


def corrupt(case, directory, paths, trusted):
    artifacts = directory / "artifacts"
    candidate = artifacts / "candidate.nii"
    if case == "cross_source":
        return write_fixture(directory / "other-dicom", "axial", variant=1)
    if case == "copied_sidecar":
        other_paths = write_fixture(directory / "other-dicom", "axial", variant=1)
        other_dir = directory / "other-job"
        other_dir.mkdir()
        other, _, _ = build_artifacts(other_dir, other_paths, "axial")
        (artifacts / "provenance.json").write_text(json.dumps(other))
    elif case == "missing_file":
        candidate.unlink()
    elif case == "tamper":
        data = bytearray(candidate.read_bytes())
        data[-1] ^= 1
        candidate.write_bytes(data)
    else:
        image = nib.load(candidate)
        data = image.get_fdata().astype(np.uint8)
        affine = image.affine.copy()
        if case == "wrong_affine":
            affine[0, 3] += 3
            save_nifti(candidate, data, affine)
        elif case == "nonbinary":
            data[0, 0, 0] = 2
            save_nifti(candidate, data, affine)
        else:
            changed = nib.Nifti1Image(data, affine)
            changed.header.set_xyzt_units("mm")
            changed.set_qform(affine, 1)
            changed.set_sform(affine, 1)
            if case == "contradictory_forms":
                bad = affine.copy()
                bad[1, 3] += 3
                changed.set_qform(bad, 1)
            elif case == "scaling":
                changed.header.set_slope_inter(2, 0)
            elif case == "units":
                changed.header.set_xyzt_units("meter")
            nib.save(changed, candidate)
    return paths


def run_case(directory, case="axial", functions=None, negative=None, source_scope=None):
    directory.mkdir(parents=True, exist_ok=False)
    gate_case = negative if negative in NEGATIVES[:12] else None
    paths = write_fixture(directory / "dicom", case, bad=gate_case)
    trusted, processing, markers = build_artifacts(directory, paths, case, functions, source_scope)
    if negative:
        paths = corrupt(negative, directory, paths, trusted)
    validation = validate_artifacts(directory / "artifacts", paths, case, trusted, markers, source_scope)
    return {"case": case, "negative": negative, **processing, "validation": validation}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--source-root", type=Path)
    parser.add_argument("--io-only", action="store_true")
    parser.add_argument("--case", choices=NEGATIVES)
    args = parser.parse_args(argv)
    reports = []
    created = False
    try:
        args.run_dir.mkdir(parents=True, exist_ok=False)
        created = True
        if args.case and not args.io_only:
            raise ValueError("negative controls require --io-only")
        if args.io_only:
            if args.source_root:
                raise ValueError("io-only cannot claim source execution")
            functions, evidence = None, []
        else:
            if not args.source_root:
                raise ValueError("cached source root required")
            functions, evidence = pipeline.load_functions(args.source_root.resolve())
        if args.case:
            reports.append(run_case(args.run_dir / args.case, negative=args.case))
        else:
            for case in CASES:
                reports.append(run_case(args.run_dir / case, case, functions, source_scope={
                    "source_commit": pipeline.SOURCE_SHA, "source_file_sha256": pipeline.SOURCE_FILES,
                    "executed_functions_digest": digest_json(evidence),
                    "scope": "cached-hash-pinned-source-subset"} if functions else None))
        status = 0
        report = {"exit_status": status, "scope": "synthetic DICOM/NIfTI research-only disk subset; no model/product/clinical PASS",
                  "source_commit": pipeline.SOURCE_SHA if functions else None, "source_functions": evidence,
                  "cases": reports, "model_session_count": 0, "model_forward_count": 0, "patient_reads": False,
                  "omitted": ["automatic T1-CE role classification", "full backend preprocessing/postprocessing and model execution",
                              "product inference/admission/annotation integration", "real-patient input and effectiveness"],
                  "io_only": args.io_only, "version": VERSION,
                  "dependency_versions": {"numpy": np.__version__, "nibabel": nib.__version__, "pydicom": pydicom.__version__}}
    except Exception as error:
        status = 2
        report = {"exit_status": status, "error": str(error), "case": args.case,
                  "scope": "fail closed; synthetic-only, no model/product PASS", "cases": reports}
    if created:
        (args.run_dir / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({"exit_status": status, "report": str(args.run_dir / "report.json") if created else None, "report_written": created, "error": report.get("error")}))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
