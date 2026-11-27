"""Read MUI's self-contained annotation exports on the verified DICOM source grid."""

import gzip
import hashlib
import json
import re
import zlib
from pathlib import Path

import numpy as np
from PySide6.QtGui import QImage, QImageReader

from project_store import ProjectLimits, _read_json

_SCHEMA = "mui-annotation-object-v2"


def nrrd_header(shape, affine):
    """Canonical inline uint8 NRRD layout used by both generations of the exporter."""
    def vector(values):
        return "(" + ",".join(format(float(value), ".17g") for value in values) + ")"

    z, y, x = shape
    directions = " ".join(vector(axis) for axis in affine[:3, :3].T)
    return (
        "NRRD0005\ntype: uint8\ndimension: 3\nspace: left-posterior-superior\n"
        f'sizes: {x} {y} {z}\nspace directions: {directions}\nspace units: "mm" "mm" "mm"\nencoding: gzip\n'
        f"space origin: {vector(affine[:3, 3])}\n\n"
    ).encode("ascii")


def patient_fields(source):
    identities = {
        (str(getattr(ds, "PatientID", "") or "").strip(),
         str(getattr(ds, "IssuerOfPatientID", "") or "").strip())
        for ds in source.datasets
    }
    if len(identities) != 1:
        raise ValueError("来源序列的患者字段不一致 / Inconsistent patient fields")
    return next(iter(identities))


def _patient_binding(source):
    payload = [source.study_uid, source.series_uid, *patient_fields(source)]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()


def object_integrity(source, mask):
    return {
        "bundle_schema": _SCHEMA,
        "patient_binding_sha256": _patient_binding(source),
        "mask_sha256": hashlib.sha256(np.ascontiguousarray(mask)).hexdigest(),
    }


def _member(directory, name):
    path = directory / name
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"缺少有效的导出文件 / Missing regular export file: {name}")
    return path


def _verify_legacy_slices(directory, mask):
    """Old bundles have binary PNG witnesses, with one fixed name per source slice."""
    slices = directory / "slices"
    if slices.is_symlink() or not slices.is_dir():
        raise ValueError("旧导出需要逐层 PNG / Legacy slices directory required")
    for index, plane in enumerate(mask, 1):
        path = _member(slices, f"{index:05}.png")
        if path.stat().st_size > plane.size * 2 + 65536:
            raise ValueError('逐层文件过大 / Slice PNG exceeds size limit')
        reader = QImageReader(str(path), b"png")
        reader.setAutoDetectImageFormat(False)
        size = reader.size()
        if (size.height(), size.width()) != plane.shape:
            raise ValueError(f"第 {index} 层 PNG 网格不匹配 / Slice PNG grid mismatch")
        image = reader.read()
        if image.isNull() or image.format() != QImage.Format_Grayscale8:
            raise ValueError(f"第 {index} 层 PNG 格式错误 / Expected grayscale PNG")
        raw = np.frombuffer(image.constBits(), dtype=np.uint8).reshape(plane.shape[0], image.bytesPerLine())
        pixels = raw[:, :plane.shape[1]]
        if not np.array_equal(pixels, (plane != 0).astype(np.uint8) * 255):
            raise ValueError(f"第 {index} 层 PNG 与三维标注不一致 / Mask and slice PNG differ")


def read_object_bundle(directory, source):
    """Return label voxels and metadata only after source, geometry and object checks."""
    root = Path(directory)
    limits = ProjectLimits()
    if root.is_symlink() or not root.is_dir():
        raise ValueError("请选择标注对象导出文件夹 / Select an annotation export folder")
    if (source is None or source.source_binding is None or source.affine is None
            or source.geometry_binding is None):
        raise ValueError("需要已连接的原始序列和几何 / Verified source grid required")
    if source.volume.size > limits.max_voxels:
        raise ValueError("标注数据超出读取容量 / Object exceeds voxel limit")
    with _member(root, "manifest.json").open("rb") as file:
        data = file.read(limits.max_metadata_bytes + 1)
    if len(data) > limits.max_metadata_bytes:
        raise ValueError("清单过大 / Manifest exceeds metadata limit")
    try:
        meta = _read_json(data)
    except (UnicodeError, RecursionError, ValueError) as exc:
        raise ValueError("标注清单无法读取 / Invalid manifest") from exc
    if not isinstance(meta, dict):
        raise ValueError("标注清单格式错误 / Invalid manifest")
    for key in ("layer_id", "lesion_id", "name"):
        token = meta.get(key)
        if not isinstance(token, str) or not token.strip() or len(token) > 256 or any(ord(char) < 32 for char in token):
            raise ValueError("需要有对象身份的标注文件夹 / Named annotation object required")
    if len(meta['name']) > 80:
        raise ValueError('对象名称过长 / Object name exceeds project limit')
    color = meta.get("color")
    if not isinstance(color, str) or (color and not re.fullmatch(r"#[0-9a-fA-F]{6}", color)):
        raise ValueError("无效的标注颜色 / Invalid object color")
    shape = source.volume.shape
    if (meta.get("source_binding") != source.source_binding
            or meta.get("geometry_binding") != source.geometry_binding
            or meta.get("shape_zyx") != list(shape)
            or meta.get("affine_xyz_to_lps_mm") != source.affine.tolist()
            or meta.get("slice_sop_instance_uids") != [str(ds.SOPInstanceUID) for ds in source.datasets]):
        raise ValueError("来源、空间或逐层顺序不匹配 / Source or spatial binding mismatch")
    legacy = not any(key in meta for key in ("bundle_schema", "patient_binding_sha256", "mask_sha256"))
    if not legacy and (meta.get("bundle_schema") != _SCHEMA
                       or meta.get("patient_binding_sha256") != _patient_binding(source)):
        raise ValueError("导出版本或患者不匹配 / Bundle version or patient mismatch")
    path = _member(root, "mask.nrrd")
    # Compare against the exporter's own inline layout before decompressing any pixels.
    expected = nrrd_header(shape, np.asarray(meta["affine_xyz_to_lps_mm"], dtype=float))
    if path.stat().st_size > source.volume.size * 1.01 + 65536:
        raise ValueError('三维文件过大 / Compressed object exceeds size limit')
    with path.open("rb") as file:
        if file.read(len(expected)) != expected:
            raise ValueError("三维标注头与来源网格不匹配 / Invalid inline NRRD header")
        mask = np.empty(shape, dtype=np.uint8)
        try:
            with gzip.GzipFile(fileobj=file, mode="rb") as stream:
                for plane in mask:
                    if stream.readinto(plane) != plane.nbytes:
                        raise ValueError("三维标注不完整 / Truncated voxel data")
                if stream.read(1):
                    raise ValueError("三维标注超出网格 / Excess voxel data")
        except (OSError, EOFError, zlib.error) as exc:
            raise ValueError("三维标注数据损坏 / Invalid compressed voxels") from exc
    if legacy:
        _verify_legacy_slices(root, mask)
    elif meta.get("mask_sha256") != hashlib.sha256(mask).hexdigest():
        raise ValueError("三维标注校验失败 / Mask checksum mismatch")
    return mask, meta
