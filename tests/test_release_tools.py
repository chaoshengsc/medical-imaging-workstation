"""Tests for GitHub release model fetcher and synthetic demo DICOM generator."""

from __future__ import annotations

import functools
import hashlib
import sys
import tempfile
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import pydicom

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import dicom_geometry
from tools.fetch_models import fetch_model, load_expected_checksums
from tools.generate_demo_dicom import generate_demo_dicom


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return


def test_fetch_models_download_verify_and_reject_bad_hash(check):
    print("[模型下载与校验脚本]")
    manifest = _ROOT / "models" / "CHECKSUMS.sha256"
    parsed = load_expected_checksums(manifest)
    check(
        "models/organs.onnx.data" in parsed and "models/recon_dl_v20.onnx.data" in parsed,
        "真实 CHECKSUMS.sha256 可解析 organs 与 recon_dl 摘要",
    )
    check(
        all(len(parsed[k]) == 64 for k in ("models/organs.onnx.data", "models/recon_dl_v20.onnx.data")),
        "两项期望摘要均为 64 位 SHA-256",
    )

    good_bytes = b"synthetic-organs-weights-payload" * 64
    good_sha = hashlib.sha256(good_bytes).hexdigest()
    bad_bytes = b"tampered-payload" * 64

    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp)
        serve_dir = tmp_root / "serve"
        work_root = tmp_root / "repo"
        serve_dir.mkdir()
        (work_root / "models").mkdir(parents=True)

        (serve_dir / "organs.onnx.data").write_bytes(good_bytes)

        test_manifest = work_root / "models" / "CHECKSUMS.sha256"
        test_manifest.write_text(
            f"{good_sha}  models/organs.onnx.data\n"
            f"{good_sha}  models/recon_dl_v20.onnx.data\n",
            encoding="utf-8",
        )

        handler = functools.partial(_QuietHandler, directory=str(serve_dir))
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_port}"

        try:
            ok, status = fetch_model(
                "organs",
                root=work_root,
                repo="unused/repo",
                tag="unused",
                base_url=base_url,
                checksums_path=test_manifest,
            )
            dest = work_root / "models" / "organs.onnx.data"
            check(ok and status == "downloaded" and dest.read_bytes() == good_bytes,
                  "正常资产下载后原子落盘且字节一致")

            ok2, status2 = fetch_model(
                "organs",
                root=work_root,
                repo="unused/repo",
                tag="unused",
                base_url=base_url,
                checksums_path=test_manifest,
            )
            check(ok2 and status2 == "verified", "二次校验命中 SHA-256 并跳过下载")

            # Missing 404 asset should fail cleanly without crashing.
            ok_404, status_404 = fetch_model(
                "recon_dl",
                root=work_root,
                repo="unused/repo",
                tag="unused",
                base_url=base_url,
                checksums_path=test_manifest,
            )
            check((not ok_404) and status_404 == "download_failed"
                  and not (work_root / "models" / "recon_dl_v20.onnx.data").exists(),
                  "远端返回 404 时优雅失败且不落盘")

            # Tampered payload (SHA mismatch) must be rejected and leave zero .part files.
            (serve_dir / "recon_dl_v20.onnx.data").write_bytes(bad_bytes)
            ok_bad, status_bad = fetch_model(
                "recon_dl",
                root=work_root,
                repo="unused/repo",
                tag="unused",
                base_url=base_url,
                checksums_path=test_manifest,
            )
            leftover_parts = list((work_root / "models").glob("*.part"))
            check((not ok_bad) and status_bad == "checksum_mismatch"
                  and not (work_root / "models" / "recon_dl_v20.onnx.data").exists()
                  and not leftover_parts,
                  "校验失败的下载文件被拒绝、不落盘且无残留临时文件")
        finally:
            server.shutdown()
            server.server_close()


def test_generate_demo_dicom_satisfies_workstation_contracts(check):
    print("[合成 CT DICOM 示例生成器]")
    with tempfile.TemporaryDirectory() as tmp:
        out_dir = Path(tmp) / "demo"
        generate_demo_dicom(out_dir, slices=16, size=64)
        files = sorted(out_dir.glob("*.dcm"))
        check(len(files) == 16, f"生成 16 个 DICOM 切片（实得 {len(files)}）")

        datasets = [pydicom.dcmread(str(fp)) for fp in files]
        geom = dicom_geometry.analyze_series(datasets, frame_shape=(64, 64))
        check(geom.hu_calibrated, "合成序列通过 HU 标定合同")
        check(geom.canonical_orientation, "合成序列通过标准轴向方位合同")
        check(geom.inplane_spacing_valid and geom.uniform_z_geometry_valid,
              "合成序列具备有效面内像素间距与均匀层距")
        check(abs((geom.slice_spacing_mm or 0.0) - 2.0) < 1e-6,
              f"层距解析为 2.0 mm（实得 {geom.slice_spacing_mm}）")

        hu_slices = [
            ds.pixel_array.astype(np.float32) * float(ds.RescaleSlope) + float(ds.RescaleIntercept)
            for ds in datasets
        ]
        vol_hu = np.stack(hu_slices, axis=0)
        check(
            vol_hu.min() <= -950 and vol_hu.max() >= 400
            and np.any((vol_hu >= -150) & (vol_hu <= -40))
            and np.any((vol_hu >= 30) & (vol_hu <= 80)),
            "合成体数据覆盖空气、脂肪(-90HU)、软组织与骨(+450HU)",
        )

        ds0 = datasets[0]
        check(
            str(ds0.PatientID) == "SYNTH-DEMO-001"
            and "SYNTHETIC" in str(ds0.PatientName)
            and str(ds0.RescaleType) == "HU",
            "合成元数据明确标示 SYNTHETIC 且显式声明 RescaleType=HU",
        )

        refused = False
        try:
            generate_demo_dicom(out_dir, slices=16, size=64, overwrite=False)
        except FileExistsError:
            refused = True
        check(refused, "未指定 overwrite 时拒绝覆盖非空目录")

        generate_demo_dicom(out_dir, slices=8, size=64, overwrite=True)
        replaced = sorted(out_dir.glob("*.dcm"))
        check(len(replaced) == 8, f"指定 overwrite=True 后干净替换旧切片（实得 {len(replaced)}）")


def main_run() -> int:
    checks: list[bool] = []
    failures: list[str] = []

    def check(condition, label):
        passed = bool(condition)
        checks.append(passed)
        print(("  PASS " if passed else "  FAIL ") + label)
        if not passed:
            failures.append(label)

    test_fetch_models_download_verify_and_reject_bad_hash(check)
    test_generate_demo_dicom_satisfies_workstation_contracts(check)
    total = len(checks)
    passed = sum(checks)
    print(f"\nCHECKS total={total} passed={passed} failed={total - passed}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main_run())
