"""Bounded, pathology-checked ReMIND MR/SEG research batch (no model execution)."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET

CASES = (2, 8, 10, 13, 15, 18, 20, 22, 25, 28, 34, 37, 45, 50, 59)
PATIENTS = tuple(f"ReMIND-{n:03d}" for n in CASES)
CEILING = 1536 * 1024 * 1024
CLINICAL_URL = "https://wiki.cancerimagingarchive.net/download/attachments/157288106/ReMIND%20Dataset%20Clinical%20Data%20September%202023.xlsx?api=v2"
CLINICAL_SHA256 = "5c416ec4a4aa40247feee993af8af017e73ec3455fd05bab8c30ee03627343e8"
P5_MANIFEST_SHA256 = "cb588eb1894301d4ce88ed1fe401a5f87cc25d2d7e1371029d1c57c8be8d3b5e"
P5_COHORT_SHA256 = "616f3ba2bbeedaf50d7f8ee27c4dd453eea32436111a1849195a2fdb2473c218"
P4_EXECUTION_SHA256 = "483d27679f73ed390b5978ff832ee0d060b8ffaeb5f89879870f5776a837a0bf"
LEGACY_P5_SHA256 = "047883772be53c67b73f05911b3f2f0a31fc0bfe03feb8d133a7f46349fef5ab"
LEGACY_OOD_SHA256 = "cf09d1e44e406de186e39c4163bf4c3770d6fb636040140d7976eba1201631d9"
SEG_REFERENCE_RECEIPT_SHA256 = "6ea8d3abe3488da6a9c66a2df918e8213dd802a2d9276271719ea1711d37e266"
QUERY_SHA256 = {"MR": "5388541438ff1c1065dd4ab55e93580342a4f6cdde2931bb9cd9ad722ae9af10", "SEG": "5dd6b82b7466cc6f0ce0e883f75e42a5a9522b30a9aaa920aa2ad97e00c69e28"}
API_V4 = "https://services.cancerimagingarchive.net/nbia-api/services/v4"
API_V1 = "https://services.cancerimagingarchive.net/nbia-api/services/v1"
MR_DESC = "3D_AX_T1_postcontrast"
SEG_DESC = "tumor seg - MR ref: 3D_AX_T1_postcontrast"
ROOT = Path(__file__).resolve().parent / "Annotation_Projects" / "remind-glioma-batch15"
CHUNK = 1024 * 1024
NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def read_url(url: str, max_bytes: int) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "MUI-ReMIND-research-batch/1.0"})
    with urllib.request.urlopen(req, timeout=90) as response:
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("metadata response exceeds bound")
    return data


def clinical_rows(xlsx: bytes) -> dict[str, dict[str, str]]:
    """Read just columns A/H/I from the official XLSX without spreadsheet dependencies."""
    out: dict[str, dict[str, str]] = {}
    with zipfile.ZipFile(io.BytesIO(xlsx)) as z:
        strings = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            strings = ["".join(t.text or "" for t in si.findall(".//m:t", NS)) for si in root.findall("m:si", NS)]
        workbook = ET.fromstring(z.read("xl/workbook.xml"))
        sheet = workbook.find("m:sheets/m:sheet", NS)
        if sheet is None:
            raise ValueError("clinical workbook has no sheet")
        rel_id = sheet.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        target = next((r.attrib["Target"] for r in rels if r.attrib.get("Id") == rel_id), None)
        if not target:
            raise ValueError("clinical sheet relationship missing")
        sheet_path = target.lstrip("/") if target.startswith("/xl/") else "xl/" + target.lstrip("/")
        root = ET.fromstring(z.read(sheet_path))
        for row in root.findall(".//m:sheetData/m:row", NS):
            vals = {}
            for cell in row.findall("m:c", NS):
                col = re.match(r"[A-Z]+", cell.attrib.get("r", ""))
                if not col or col.group() not in {"A", "H", "I"}:
                    continue
                v = cell.find("m:v", NS)
                inline = cell.find("m:is", NS)
                value = v.text if v is not None else "".join(t.text or "" for t in inline.findall(".//m:t", NS)) if inline is not None else ""
                if cell.attrib.get("t") == "s":
                    value = strings[int(value)]
                vals[col.group()] = (value or "").strip()
            try:
                n = int(float(vals.get("A", "")))
            except ValueError:
                continue
            patient = f"ReMIND-{n:03d}"
            if patient in out:
                raise ValueError(f"duplicate clinical patient {patient}")
            out[patient] = {"who_grade": vals.get("H", ""), "histopathology": vals.get("I", "")}
    return out


def p5_evidence_snapshot(project_root: Path) -> dict:
    """Validate small pinned metadata and historical receipts; never read images or weights."""
    root = Path(project_root).resolve()
    paths = {
        "clinical": ("remind-glioma-batch15/metadata/clinical.xlsx", CLINICAL_SHA256),
        "glioma_manifest": ("remind-glioma-batch15/manifest.json", P5_MANIFEST_SHA256),
        "cohort": ("classification-prototype-45/cohort.json", P5_COHORT_SHA256),
        "p4_execution": ("goal-20261024/P4-vs-seg-pkg04a-ood/pkg_p4_04a_execution_report.json", P4_EXECUTION_SHA256),
        "legacy_p5": ("goal-20261024/P4-vs-seg-audit-01/p5_readonly_audit.json", LEGACY_P5_SHA256),
        "legacy_ood": ("goal-20261024/P4-vs-seg-audit-01/ood_precheck_and_p5_feasibility.json", LEGACY_OOD_SHA256),
        "seg_reference_receipt": ("research_model_artifacts/raidionics-meningioma-v12-95775129/remind017-real-cpu-20260927-01/seg-reference-audit.json", SEG_REFERENCE_RECEIPT_SHA256),
    }
    data = {}
    sources = {}
    for name, (rel, expected) in paths.items():
        path = root / "Annotation_Projects" / rel
        parent = path.parent
        while parent != root:
            if parent.is_symlink():
                raise ValueError(f"P5 metadata source has linked parent: {name}")
            parent = parent.parent
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 200_000:
            raise ValueError(f"P5 metadata source missing, linked or oversized: {name}")
        raw = path.read_bytes()
        if sha256(raw) != expected:
            raise ValueError(f"P5 metadata SHA-256 mismatch: {name}")
        data[name] = raw
        sources[name] = {"path": str(path.relative_to(root)), "sha256": expected}
    clinical = clinical_rows(data["clinical"])
    remind = clinical.get("ReMIND-017")
    if remind != {"who_grade": "2", "histopathology": "Atypical meningioma"}:
        raise ValueError("ReMIND-017 clinical pathology mismatch")
    manifest = json.loads(data["glioma_manifest"])
    cases = manifest.get("cases", [])
    if (manifest.get("clinical_sha256") != CLINICAL_SHA256 or len(cases) != 15
            or "ReMIND-017" in manifest.get("patients", [])
            or any(c.get("patient_id") == "ReMIND-017" for c in cases)
            or any(c.get("histopathology") not in {"Astrocytoma", "Oligodendroglioma", "Glioblastoma"} for c in cases)):
        raise ValueError("P5 glioma manifest content mismatch")
    cohort = json.loads(data["cohort"])
    if (len(cohort.get("records", [])) != 45 or cohort.get("stage") != "data_prepared_not_trained"
            or cohort.get("reference_mask_assisted") is not True
            or cohort.get("source_label_confounding") is not True
            or cohort.get("source_only_baseline", {}).get("correct") != 15
            or cohort.get("source_only_baseline", {}).get("total") != 15):
        raise ValueError("P5 cohort state mismatch")
    execution = json.loads(data["p4_execution"])
    legacy_p5 = json.loads(data["legacy_p5"])
    legacy_ood = json.loads(data["legacy_ood"])
    seg_receipt = json.loads(data["seg_reference_receipt"])
    legacy_raid = next((c for c in legacy_p5.get("local_candidate_components", [])
                        if c.get("component_id") == "raidionics-mri-meningioma-onnx-v12"), {})
    legacy_case = (legacy_raid.get("exploratory_local_evidence", {})
                   .get("remind_017_glioma_ood_case", {}))
    seg_display = seg_receipt.get("reference_mask", {}).get("label")
    if (legacy_p5.get("schema") != "mui-p5-lesion-type-readonly-audit-v1"
            or legacy_ood.get("schema") != "mui-p5-ood-precheck-and-feasibility-v2"
            or seg_display != "Glioma"
            or legacy_case.get("reference_label") != seg_display
            or seg_receipt.get("model_candidate", {}).get("foreground_voxels") != 168
            or abs(seg_receipt.get("overlap", {}).get("dice", -1) - 0.5808695652173913) > 1e-12
            or legacy_case.get("predicted_foreground_voxels_on_glioma") != 168
            or abs(legacy_case.get("overlap_dice_with_glioma_seg", -1) - 0.5808695652173913) > 1e-12):
        raise ValueError("legacy report schema or SEG display evidence mismatch")
    if (execution.get("package_id") != "PKG-P4-04A"
            or execution.get("cases_executed_count") != 7
            or execution.get("real_forward_executed") is not True
            or execution.get("all_cases_succeeded") is not True
            or len(execution.get("cases", [])) != 7
            or {c.get("case_id") for c in execution["cases"]} != {
                "ReMIND-017", "BraTS-MEN-RT-0498-1", "BraTS-MEN-RT-0299-1",
                "BraTS-MEN-RT-0478-1", "BraTS-MEN-RT-0422-1",
                "BraTS-MEN-RT-0528-1", "BraTS-MEN-RT-0200-1",
            }
            or any(c.get("status") != "succeeded" or c.get("type_status") != "unknown" for c in execution["cases"])
            or any(c.get("pathology") != "meningioma" for c in execution["cases"]
                   if c.get("case_id") != "ReMIND-017")
            or execution.get("product_execution_admission") is not False
            or execution.get("lesion_type_admission") is not False):
        raise ValueError("P4 execution receipt mismatch")
    return {
        "sources": sources,
        "remind_017": {"clinical_histopathology": remind["histopathology"],
                       "clinical_who_grade": remind["who_grade"],
                       "seg_display_label": seg_display,
                       "seg_label_role": "pinned historical SEG reference receipt display text; not clinical pathology or new DICOM decode"},
        "glioma_manifest_cases": len(cases),
        "cohort_records": len(cohort["records"]),
        "cohort_stage": cohort["stage"],
        "reference_mask_assisted": cohort["reference_mask_assisted"],
        "source_label_confounding": cohort["source_label_confounding"],
        "source_only_validation": cohort["source_only_baseline"],
        "p4_execution": {"status": "HISTORICAL_COMPLETED_AUTHORIZATION_CONSUMED",
                         "cases_executed_count": 7,
                         "non_vs_meningioma_cases_count": 7,
                         "glioma_cases_count": 0,
                         "false_positive_activation_cases": execution["summary_metrics"]["cases_with_false_positive_activation"],
                         "product_execution_admission": False,
                         "lesion_type_admission": False},
    }


def select_manifest(clinical: dict, mr_rows: list, seg_rows: list, hashes: dict) -> dict:
    cases = []
    for patient in PATIENTS:
        pathology = clinical.get(patient)
        if not pathology or pathology["histopathology"].strip().casefold() not in {"astrocytoma", "oligodendroglioma", "glioblastoma"}:
            raise ValueError(f"{patient}: clinical pathology is not an eligible glioma")
        series = []
        for rows, modality, desc in ((mr_rows, "MR", MR_DESC), (seg_rows, "SEG", SEG_DESC)):
            matches = [r for r in rows if r.get("PatientID") == patient and r.get("StudyDesc") == "Preop" and r.get("Modality") == modality and r.get("SeriesDescription") == desc]
            if len(matches) != 1:
                raise ValueError(f"{patient}: {modality} selection yielded {len(matches)}")
            r = matches[0]
            uid = str(r.get("SeriesInstanceUID", ""))
            study = str(r.get("StudyInstanceUID", ""))
            size = int(r.get("FileSize", 0))
            count = int(r.get("ImageCount", 0))
            if not re.fullmatch(r"[0-9.]+", uid) or not study or size <= 0 or count <= 0:
                raise ValueError(f"{patient}: invalid {modality} UID/size/count")
            series.append({"modality": modality, "series_instance_uid": uid, "study_instance_uid": study, "series_description": desc, "image_count": count, "official_uncompressed_bytes": size, "license_name": r.get("LicenseName"), "license_uri": r.get("LicenseURI")})
        if series[0]["study_instance_uid"] != series[1]["study_instance_uid"]:
            raise ValueError(f"{patient}: MR/SEG StudyInstanceUID mismatch")
        cases.append({"patient_id": patient, **pathology, "series": series})
    total = sum(s["official_uncompressed_bytes"] for c in cases for s in c["series"])
    if total > CEILING:
        raise ValueError("official uncompressed size exceeds transfer ceiling")
    return {"schema": "mui-remind-glioma-batch15-v1", "clinical_sha256": hashes["clinical"], "query_sha256": {"MR": hashes["MR"], "SEG": hashes["SEG"]}, "patients": list(PATIENTS), "official_uncompressed_bytes": total, "transfer_ceiling_bytes": CEILING, "cases": cases}


def prepare_metadata(root: Path = ROOT) -> dict:
    meta = root / "metadata"
    meta.mkdir(parents=True, exist_ok=True)
    clinical_path = meta / "clinical.xlsx"
    if clinical_path.exists():
        clinical = clinical_path.read_bytes()
    else:
        clinical = read_url(CLINICAL_URL, 2 * 1024 * 1024)
    if sha256(clinical) != CLINICAL_SHA256:
        raise ValueError("official clinical XLSX hash changed; new version requires review")
    if not clinical_path.exists():
        clinical_path.write_bytes(clinical)
    rows = {}
    hashes = {"clinical": sha256(clinical)}
    for modality in ("MR", "SEG"):
        path = meta / f"getSeries-{modality}.json"
        url = API_V4 + "/getSeries?" + urllib.parse.urlencode({"Collection": "ReMIND", "Modality": modality, "format": "json"})
        data = path.read_bytes() if path.exists() else read_url(url, 4 * 1024 * 1024)
        if sha256(data) != QUERY_SHA256[modality]:
            raise ValueError(f"{modality} catalog hash changed; new version requires review")
        parsed = json.loads(data)
        if not isinstance(parsed, list):
            raise ValueError(f"{modality} response is not a list")
        if not path.exists():
            path.write_bytes(data)
        rows[modality] = parsed
        hashes[modality] = sha256(data)
    manifest = select_manifest(clinical_rows(clinical), rows["MR"], rows["SEG"], hashes)
    write_json(root / "manifest.json", manifest)
    return manifest


def validate_cached_manifest(manifest: dict, root: Path = ROOT) -> None:
    """Rebuild from pinned cached source bytes before any image decode or ROI write."""
    meta = root / "metadata"
    clinical = (meta / "clinical.xlsx").read_bytes()
    if sha256(clinical) != CLINICAL_SHA256:
        raise ValueError("cached clinical XLSX differs from pinned version")
    rows = {}
    for modality in ("MR", "SEG"):
        data = (meta / f"getSeries-{modality}.json").read_bytes()
        if sha256(data) != QUERY_SHA256[modality]:
            raise ValueError(f"cached {modality} catalog differs from pinned version")
        rows[modality] = json.loads(data)
    expected = select_manifest(clinical_rows(clinical), rows["MR"], rows["SEG"], {"clinical": CLINICAL_SHA256, **QUERY_SHA256})
    if manifest != expected:
        raise ValueError("manifest differs from pinned clinical/catalog selection")


def validate_zip(path: Path, expected_count: int, max_uncompressed: int) -> dict:
    with zipfile.ZipFile(path) as z:
        entries = z.infolist()
        if len(entries) > expected_count + 5:
            raise ValueError("ZIP has too many entries")
        names = set()
        dcm = []
        total = 0
        for e in entries:
            p = PurePosixPath(e.filename)
            if e.filename.startswith("/") or ".." in p.parts or "\\" in e.filename or e.is_dir() and e.file_size:
                raise ValueError("unsafe ZIP path")
            if e.filename in names or (e.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("duplicate or symbolic-link ZIP member")
            names.add(e.filename)
            total += e.file_size
            if total > max_uncompressed * 2 + CHUNK:
                raise ValueError("ZIP expanded size exceeds bound")
            if e.filename.lower().endswith(".dcm"):
                dcm.append(e.filename)
        if len(dcm) != expected_count:
            raise ValueError(f"ZIP DICOM count {len(dcm)} != expected {expected_count}")
        if not dcm:
            raise ValueError("ZIP lacks DICOM")
    return {"dicom_count": len(dcm), "uncompressed_bytes": total}


def _ledger(root: Path) -> tuple[Path, dict]:
    path = root / "transfer_ledger.json"
    obj = json.loads(path.read_text()) if path.exists() else {"schema": "mui-remind-transfer-ledger-v1", "ceiling_bytes": CEILING, "reserved_bytes": 0, "series": {}}
    if obj.get("ceiling_bytes") != CEILING or obj.get("reserved_bytes", 0) > CEILING:
        raise ValueError("invalid transfer ledger")
    return path, obj


def download_series(manifest: dict, root: Path = ROOT) -> dict:
    """Reserve each network read in a durable ledger before reading; never auto-retry failures."""
    prepare_metadata(root)
    validate_cached_manifest(manifest, root)
    ledger_path, ledger = _ledger(root)
    for case in manifest["cases"]:
        for series in case["series"]:
            uid = series["series_instance_uid"]
            target = root / "series-zips" / case["patient_id"] / (series["modality"] + ".zip")
            target.parent.mkdir(parents=True, exist_ok=True)
            previous = ledger["series"].get(uid)
            if previous:
                if previous["status"] != "complete":
                    raise RuntimeError(f"{uid}: previous failed/interrupted download requires manual review")
                if not target.exists() or file_sha256(target) != previous["sha256"]:
                    raise RuntimeError(f"{uid}: completed ZIP missing or hash changed")
                validate_zip(target, series["image_count"], series["official_uncompressed_bytes"])
                continue
            if target.exists() or target.with_suffix(".zip.partial").exists():
                raise RuntimeError(f"{uid}: existing unreceipted file requires manual review")
            partial = target.with_suffix(".zip.partial")
            entry = {"patient_id": case["patient_id"], "modality": series["modality"], "status": "in_progress", "reserved_bytes": 0}
            ledger["series"][uid] = entry
            write_json(ledger_path, ledger)
            url = API_V1 + "/getImageWithMD5Hash?" + urllib.parse.urlencode({"SeriesInstanceUID": uid})
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "MUI-ReMIND-research-batch/1.0"})
                with urllib.request.urlopen(req, timeout=120) as response, partial.open("xb") as f:
                    while True:
                        remaining = CEILING - ledger["reserved_bytes"]
                        if remaining <= 0:
                            raise ValueError("cumulative transfer ceiling reached")
                        allocation = min(CHUNK, remaining)
                        ledger["reserved_bytes"] += allocation
                        entry["reserved_bytes"] += allocation
                        write_json(ledger_path, ledger)
                        chunk = response.read(allocation)
                        if not chunk:
                            break
                        f.write(chunk)
                    f.flush()
                    os.fsync(f.fileno())
                info = validate_zip(partial, series["image_count"], series["official_uncompressed_bytes"])
                entry.update({"status": "complete", "sha256": file_sha256(partial), "zip_bytes": partial.stat().st_size, **info})
                partial.replace(target)
            except Exception as exc:
                entry.update({"status": "failed", "error": f"{type(exc).__name__}: {exc}", "partial_bytes_on_disk": partial.stat().st_size if partial.exists() else 0})
                write_json(ledger_path, ledger)
                raise
            write_json(ledger_path, ledger)
    return ledger


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("metadata", "download", "export", "all"))
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--resample-research", action="store_true", help="Use explicit physical nearest-neighbor pullback only for strict-grid failures")
    args = parser.parse_args()
    manifest = prepare_metadata(args.root) if args.stage in ("metadata", "all") else json.loads((args.root / "manifest.json").read_text())
    if args.stage in ("download", "all"):
        download_series(manifest, args.root)
    if args.stage in ("export", "all"):
        from p5_remind_geometry import export_batch
        validate_cached_manifest(manifest, args.root)
        export_batch(manifest, args.root, resample_research=args.resample_research)


if __name__ == "__main__":
    main()
