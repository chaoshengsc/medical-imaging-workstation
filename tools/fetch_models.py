"""Download and SHA-256 verify external ONNX model weights from GitHub Releases."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_REPO = "chaoshengsc/medical-imaging-workstation"
DEFAULT_TAG = "models-v1.0"
MODEL_SPECS: dict[str, str] = {
    "organs": "models/organs.onnx.data",
    "recon_dl": "models/recon_dl_v20.onnx.data",
}
_CHECKSUM_LINE_RE = re.compile(r"^([0-9a-f]{64})\s+(\S+)$")
_CHUNK_BYTES = 1 << 20


def repo_root() -> Path:
    """Return the repository root directory."""
    return Path(__file__).resolve().parent.parent


def load_expected_checksums(checksums_path: Path) -> dict[str, str]:
    """Parse ``models/CHECKSUMS.sha256`` as the single source of truth."""
    if not checksums_path.is_file():
        raise FileNotFoundError(f"Checksum manifest not found: {checksums_path}")
    entries: dict[str, str] = {}
    for raw_line in checksums_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _CHECKSUM_LINE_RE.match(line)
        if match is None:
            raise ValueError(f"Invalid checksum line in {checksums_path}: {line!r}")
        digest, rel_path = match.groups()
        entries[rel_path] = digest
    return entries


def sha256_file(path: Path) -> str:
    """Compute the SHA-256 hex digest of a file using 1 MiB chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def build_download_url(filename: str, repo: str, tag: str, base_url: str | None) -> str:
    """Build the download URL for a release asset."""
    if base_url:
        return f"{base_url.rstrip('/')}/{filename}"
    return f"https://github.com/{repo}/releases/download/{tag}/{filename}"


def _format_size(num_bytes: int) -> str:
    return f"{num_bytes / (1 << 20):.1f} MiB"


def fetch_model(
    key: str,
    *,
    root: Path,
    repo: str,
    tag: str,
    base_url: str | None = None,
    force: bool = False,
    check_only: bool = False,
    timeout: int = 60,
    checksums_path: Path | None = None,
) -> tuple[bool, str]:
    """Verify or download a single external weight blob atomically.

    Returns ``(ok, status)`` where ``status`` is one of ``verified``,
    ``downloaded``, ``missing``, ``checksum_mismatch``, or ``download_failed``.
    """
    if key not in MODEL_SPECS:
        raise KeyError(f"Unknown model key: {key!r}")
    rel_path = MODEL_SPECS[key]
    manifest = checksums_path or (root / "models" / "CHECKSUMS.sha256")
    checksums = load_expected_checksums(manifest)
    if rel_path not in checksums:
        raise KeyError(f"{rel_path} not present in {manifest}")
    expected_sha = checksums[rel_path]
    dest = root / rel_path

    if dest.exists() and not force:
        actual_sha = sha256_file(dest)
        if actual_sha == expected_sha:
            print(f"[OK] {rel_path}: verified ({actual_sha[:12]}...)")
            return True, "verified"
        if check_only:
            print(
                f"[FAIL] {rel_path}: checksum mismatch "
                f"(expected {expected_sha[:12]}..., got {actual_sha[:12]}...)",
                file=sys.stderr,
            )
            return False, "checksum_mismatch"
        print(f"[WARN] {rel_path}: existing file failed SHA-256 check, re-downloading.")

    if check_only:
        print(f"[MISSING] {rel_path}: not found locally.")
        return False, "missing"

    url = build_download_url(dest.name, repo, tag, base_url)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        parsed = urllib.parse.urlparse(url)
        req = urllib.request.Request(url, headers={"User-Agent": "MUI-Model-Fetcher/1.0"})
        if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            open_cm = opener.open(req, timeout=timeout)
        else:
            open_cm = urllib.request.urlopen(req, timeout=timeout)
        with open_cm as resp:
            total_header = resp.headers.get("Content-Length")
            total_bytes = int(total_header) if total_header and total_header.isdigit() else 0
            fd, raw_tmp = tempfile.mkstemp(
                dir=str(dest.parent), prefix=f".{dest.name}.", suffix=".part"
            )
            os.close(fd)
            tmp_path = Path(raw_tmp)

            digest = hashlib.sha256()
            written = 0
            next_report = 10
            print(f"[GET] Downloading {rel_path} from {url} ...")
            with tmp_path.open("wb") as out:
                while True:
                    chunk = resp.read(_CHUNK_BYTES)
                    if not chunk:
                        break
                    out.write(chunk)
                    digest.update(chunk)
                    written += len(chunk)
                    if total_bytes > 0:
                        pct = int(written * 100 / total_bytes)
                        if pct >= next_report:
                            print(
                                f"  ... {pct:3d}% ({_format_size(written)} / {_format_size(total_bytes)})",
                                file=sys.stderr,
                            )
                            while next_report <= pct:
                                next_report += 20

        actual_sha = digest.hexdigest()
        if actual_sha != expected_sha:
            print(
                f"[FAIL] {rel_path}: downloaded SHA-256 mismatch "
                f"(expected {expected_sha}, got {actual_sha}). File discarded.",
                file=sys.stderr,
            )
            return False, "checksum_mismatch"

        os.replace(tmp_path, dest)
        tmp_path = None
        print(f"[OK] {rel_path}: downloaded and verified ({actual_sha[:12]}...)")
        return True, "downloaded"
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            print(
                f"[WARN] {rel_path}: not published at {url} (HTTP 404). "
                "The workstation remains usable with fallback / disabled DL view.",
                file=sys.stderr,
            )
        else:
            print(f"[WARN] {rel_path}: HTTP error {exc.code} from {url}: {exc.reason}", file=sys.stderr)
        return False, "download_failed"
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        print(f"[WARN] {rel_path}: download failed ({exc}).", file=sys.stderr)
        return False, "download_failed"
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download and SHA-256 verify external ONNX model weights for MUI."
    )
    parser.add_argument(
        "--only",
        choices=("all", "organs", "recon_dl"),
        default="all",
        help="Select which external weight file(s) to check or download (default: all).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify local files against models/CHECKSUMS.sha256 without downloading.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download even if a verified file already exists locally.",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("MUI_MODEL_REPO", DEFAULT_REPO),
        help=f"GitHub owner/repo hosting the Release (default: {DEFAULT_REPO}).",
    )
    parser.add_argument(
        "--tag",
        default=os.environ.get("MUI_MODEL_RELEASE_TAG", DEFAULT_TAG),
        help=f"GitHub Release tag (default: {DEFAULT_TAG}).",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("MUI_MODEL_BASE_URL") or None,
        help="Optional base URL overriding GitHub Releases (also via MUI_MODEL_BASE_URL).",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=repo_root(),
        help="Repository root directory (defaults to parent of tools/).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=60,
        help="HTTP request timeout in seconds (default: 60).",
    )
    args = parser.parse_args(argv)

    targets = ["organs", "recon_dl"] if args.only == "all" else [args.only]
    results: dict[str, tuple[bool, str]] = {}
    for key in targets:
        results[key] = fetch_model(
            key,
            root=args.root,
            repo=args.repo,
            tag=args.tag,
            base_url=args.base_url,
            force=args.force,
            check_only=args.check,
            timeout=args.timeout,
        )

    ok_count = sum(1 for ok, _ in results.values() if ok)
    print(f"\nSummary: {ok_count}/{len(results)} model weight file(s) ready.")
    if "organs" in results and results["organs"][0]:
        print(
            "Notice: models/organs.onnx.data originates from TotalSegmentator v2 (Task 291, Apache-2.0). "
            "See THIRD_PARTY_NOTICES.md and licenses/APACHE-2.0.txt."
        )
    return 0 if ok_count == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
