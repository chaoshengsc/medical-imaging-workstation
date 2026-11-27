"""CT/MR 来源网格、患者空间与检查文档；无 Qt，无模型推理副作用。"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace

import numpy as np
import pydicom
from pydicom.uid import CTImageStorage, MRImageStorage

from annotation_state import (
    AnnotationLayer,
    EditHistory,
    add_ai_result,
    adopt_ai_command,
    adopt_registration_command,
    annotations_command,
    create_lesion_command,
    mask_command,
    replace_mask_command,
)
from dicom_geometry import SeriesGeometry, analyze_series, bounded_mr_grid_fit, series_fingerprint
from series_registration import result_matrix, validate_registration_state


def _int_tag(ds, name, default=0):
    """DICOM 整数侧 helper；空值和非有限数字不能泄漏到排序/shape。"""
    try:
        value = getattr(ds, name, default)
        return default if value is None else int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def is_supported_classic_image(ds):
    modality = str(getattr(ds, 'Modality', '')).upper()
    return (str(getattr(ds, 'SOPClassUID', '')) ==
            {'CT': str(CTImageStorage), 'MR': str(MRImageStorage)}.get(modality, '!')
            and (not hasattr(ds, 'NumberOfFrames') or _int_tag(ds, 'NumberOfFrames', -1) == 1)
            and not hasattr(ds, 'SharedFunctionalGroupsSequence')
            and not hasattr(ds, 'PerFrameFunctionalGroupsSequence'))


def _uid(ds, name):
    return str(getattr(ds, name, '') or '').strip()


def _patient_id(ds):
    return _uid(ds, 'PatientID')


def _patient_issuer(ds):
    return _uid(ds, 'IssuerOfPatientID')


def _patient_identity_pair(ds) -> tuple[str, str]:
    return (_patient_id(ds), _patient_issuer(ds))


def datasets_patient_identity(datasets) -> tuple[str, str] | None:
    """返回序列唯一且非空的 (PatientID, IssuerOfPatientID)；缺 PatientID 或片间冲突时返回 None。"""
    if not datasets:
        return None
    pairs = {_patient_identity_pair(ds) for ds in datasets}
    if len(pairs) != 1:
        return None
    pid, issuer = next(iter(pairs))
    return (pid, issuer) if pid else None


def source_patient_identity(source) -> tuple[str, str] | None:
    datasets = getattr(source, 'datasets', None) or ()
    if datasets:
        return datasets_patient_identity(datasets)
    pid = getattr(source, 'patient_id', None)
    if isinstance(pid, str) and pid.strip():
        issuer = getattr(source, 'patient_issuer', '')
        issuer_str = issuer.strip() if isinstance(issuer, str) else ''
        return (pid.strip(), issuer_str)
    return None


def merge_patient_identities(identities):
    """核对已知患者字段；旧工程缺失的机构保持 None，明确空机构仍参与冲突检查。"""
    identities = [identity for identity in identities if identity is not None]
    patient_ids = {pid for pid, _ in identities}
    issuers = {issuer for _, issuer in identities if issuer is not None}
    if len(patient_ids) > 1 or len(issuers) > 1:
        raise ValueError('Series PatientID or issuer does not match the study document patient')
    if not patient_ids:
        return None
    return next(iter(patient_ids)), next(iter(issuers), None)


def source_patient_id(source) -> str:
    ident = source_patient_identity(source)
    return ident[0] if ident is not None else ''


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


def _source_binding(datasets, frames, unit):
    study, series = _uid(datasets[0], 'StudyInstanceUID'), _uid(datasets[0], 'SeriesInstanceUID')
    sops = [_uid(ds, 'SOPInstanceUID') for ds in datasets]
    if (not study or not series or not all(sops) or len(set(sops)) != len(sops)
            or any(_uid(ds, 'StudyInstanceUID') != study
                   or _uid(ds, 'SeriesInstanceUID') != series for ds in datasets)):
        return None
    frame_ids = []
    for ds, raw in zip(datasets, frames, strict=True):
        if (_int_tag(ds, 'Rows'), _int_tag(ds, 'Columns')) != raw.shape:
            return None
        # 对解码后的原始样本做摘要，传输语法/文件移动不改变标注来源。
        pixels = np.ascontiguousarray(raw, dtype=raw.dtype.newbyteorder('<'))
        frame_ids.append({'sop': _uid(ds, 'SOPInstanceUID'), 'dtype': pixels.dtype.str,
                          'pixels': hashlib.sha256(pixels.tobytes()).hexdigest(),
                          'rescale': [float(ds.RescaleSlope), float(ds.RescaleIntercept)]
                          if unit == 'HU' else None})
    payload = {'schema': 'dicom-source-v1', 'study_uid': study, 'series_uid': series,
               'shape': [len(frames), *frames[0].shape], 'array_order': 'zyx',
               'modality': str(datasets[0].Modality), 'unit': unit, 'frames': frame_ids}
    return {**payload, 'digest': _digest(payload)}


def _source_affine(datasets, geometry):
    if not (geometry.inplane_spacing_valid and geometry.uniform_z_geometry_valid):
        return None
    ds = datasets[0]
    iop = np.asarray(ds.ImageOrientationPatient, dtype=float)
    spacing = np.asarray(ds.PixelSpacing, dtype=float)
    affine = np.eye(4)
    # affine 输入 (x,y,z)，数组仍为 [z,y,x]；绝不以 SliceThickness 填缺失层距。
    affine[:3, 0] = iop[:3] * spacing[1]
    affine[:3, 1] = iop[3:] * spacing[0]
    affine[:3, 2] = np.cross(iop[:3], iop[3:]) * geometry.slice_spacing_mm
    affine[:3, 3] = np.asarray(ds.ImagePositionPatient, dtype=float)
    affine.flags.writeable = False
    return affine


@dataclass(frozen=True)
class SeriesVolume:
    """完整解码但尚未接入 UI 的序列；缺来源绑定时只允许阅片。"""

    datasets: tuple
    volume: np.ndarray
    geometry: SeriesGeometry
    source_binding: dict | None
    affine: np.ndarray | None
    intensity_unit: str
    bounded_geometry_proof_json: str | None = None
    patient_id: str = ''
    patient_issuer: str = ''

    @property
    def patient_identity(self) -> tuple[str, str] | None:
        return source_patient_identity(self)

    @property
    def study_uid(self):
        return _uid(self.datasets[0], 'StudyInstanceUID')

    @property
    def series_uid(self):
        return _uid(self.datasets[0], 'SeriesInstanceUID')

    @property
    def modality(self):
        return str(self.datasets[0].Modality).upper()

    @property
    def geometry_binding(self):
        if self.affine is None:
            return None
        binding = {'schema': ('dicom-space-bounded-mr-v1' if self.bounded_geometry_proof_json
                              else 'dicom-space-v1'),
                   'affine_lps': self.affine.tolist(),
                   'fingerprint': series_fingerprint(self.datasets, self.volume.shape)}
        if self.bounded_geometry_proof_json:
            binding['fit_proof'] = json.loads(self.bounded_geometry_proof_json)
        return binding

    @classmethod
    def from_datasets(cls, datasets, *, allow_bounded_mr_grid=False):
        datasets = tuple(datasets)
        if type(allow_bounded_mr_grid) is not bool:
            raise ValueError('Bounded MR grid opt-in must be an explicit boolean')
        if not datasets or not all(is_supported_classic_image(ds) for ds in datasets):
            raise ValueError('Only Classic single-frame CT/MR images are supported')
        if len({str(ds.Modality).upper() for ds in datasets}) != 1:
            raise ValueError('A series cannot mix CT and MR')
        patient_pairs = {_patient_identity_pair(ds) for ds in datasets}
        if len(patient_pairs) != 1:
            raise ValueError('A series cannot mix multiple patients')
        patient_id, patient_issuer = next(iter(patient_pairs))
        geometry = analyze_series(datasets)
        modality = str(datasets[0].Modality).upper()
        if allow_bounded_mr_grid and modality != 'MR':
            raise ValueError('Bounded source-grid fitting is research-only and MR-only')
        if allow_bounded_mr_grid and geometry.sort_indices is None:
            raise ValueError('Bounded MR grid requires complete source positions and orientation')
        order = (geometry.sort_indices if geometry.sort_indices is not None else
                 sorted(range(len(datasets)),
                        key=lambda i: (_int_tag(datasets[i], 'InstanceNumber'),
                                       _uid(datasets[i], 'SOPInstanceUID'))))
        datasets = tuple(datasets[i] for i in order)
        bounded_affine = None
        geometry_proof = None
        if allow_bounded_mr_grid:
            declared_shapes = {(int(getattr(ds, 'Rows', 0)), int(getattr(ds, 'Columns', 0)))
                               for ds in datasets}
            if len(declared_shapes) != 1 or min(next(iter(declared_shapes))) <= 0:
                raise ValueError('Bounded MR grid requires one consistent image matrix')
            rows, columns = next(iter(declared_shapes))
            legacy_affine = _source_affine(datasets, geometry)
            bounded_affine, geometry_proof = bounded_mr_grid_fit(
                datasets, (len(datasets), rows, columns), legacy_affine=legacy_affine)
        frames = [np.asarray(ds.pixel_array) for ds in datasets]
        if any(raw.ndim != 2 or raw.shape != frames[0].shape for raw in frames):
            raise ValueError('A source grid requires consistent single-frame matrices')
        geometry = analyze_series(datasets, frame_shape=frames[0].shape)
        # HU 证明仅在 CT 入口有效：MRI 中的 rescale 标签不能开放 CT consumers。
        if str(datasets[0].Modality).upper() != 'CT':
            geometry = replace(geometry, hu_calibrated=False)
        unit = 'HU' if geometry.hu_calibrated else 'stored'
        binding = _source_binding(datasets, frames, unit)
        volume = np.stack([raw.astype(np.float32) * float(ds.RescaleSlope)
                           + float(ds.RescaleIntercept) if unit == 'HU'
                           else raw.astype(np.float32)
                           for ds, raw in zip(datasets, frames, strict=True)])
        if not np.all(np.isfinite(volume)):
            raise ValueError('Decoded intensities must be finite')
        volume.flags.writeable = False
        if allow_bounded_mr_grid:
            if geometry_proof is None:
                affine = legacy_affine
            else:
                affine = bounded_affine
        else:
            affine = _source_affine(datasets, geometry)
        proof_json = (json.dumps(geometry_proof, sort_keys=True, separators=(',', ':'), allow_nan=False)
                      if geometry_proof is not None else None)
        return cls(datasets, volume, geometry, binding,
                   affine, unit, proof_json, patient_id=patient_id, patient_issuer=patient_issuer)


@dataclass(frozen=True)
class ReadResult:
    series: tuple[SeriesVolume, ...]
    warnings: tuple[str, ...]


@dataclass(init=False)
class SeriesRecord:
    """序列状态独立于当前显示；切换序列只更换 UI 引用。"""

    source: SeriesVolume | None
    source_binding: dict | None
    geometry_binding: dict | None
    layers: dict[str, AnnotationLayer]
    active_layer_id: str
    annotations: dict = field(default_factory=lambda: {'all': []})
    cursor: list = field(default_factory=lambda: [0, 0, 0])
    ai_status: dict = field(default_factory=dict)
    visited: bool = False
    statistics: list = field(default_factory=list)
    patient_id: str | None = None
    patient_issuer: str | None = None

    def __init__(self, source, source_binding, geometry_binding, working_mask, confidence=None,
                 annotations=None, cursor=None, patient_id=None, patient_issuer=None):
        self.source, self.source_binding, self.geometry_binding = source, source_binding, geometry_binding
        if patient_id is None and source is not None:
            ident = source_patient_identity(source)
            if ident is not None:
                patient_id, patient_issuer = ident
            else:
                patient_id, patient_issuer = '', ''
        self.patient_id = patient_id
        self.patient_issuer = patient_issuer
        self.active_layer_id = 'working-organs'
        self.layers = {self.active_layer_id: AnnotationLayer(self.active_layer_id, working_mask, confidence)}
        self.layers['working-manual'] = AnnotationLayer('working-manual', np.zeros_like(working_mask),
            kind='lesion', provenance={'origin': 'manual', 'modified': False}, lesion_id=uuid.uuid4().hex)
        self.annotations = {'all': []} if annotations is None else annotations
        self.cursor = [0, 0, 0] if cursor is None else cursor
        self.ai_status, self.visited = {}, False
        self.statistics = []

    @property
    def patient_identity(self) -> tuple[str, str | None] | None:
        if self.source is not None:
            return source_patient_identity(self.source)
        if isinstance(self.patient_id, str) and self.patient_id.strip():
            issuer = self.patient_issuer.strip() if isinstance(self.patient_issuer, str) else None
            return (self.patient_id.strip(), issuer)
        return None

    @property
    def working_mask(self):
        return self.layers[self.active_layer_id].mask

    @working_mask.setter
    def working_mask(self, value):
        self.layers[self.active_layer_id].mask = value

    @property
    def confidence(self):
        return self.layers[self.active_layer_id].confidence

    @confidence.setter
    def confidence(self, value):
        self.layers[self.active_layer_id].confidence = value

    @classmethod
    def from_source(cls, source):
        ident = source_patient_identity(source)
        return cls(source, source.source_binding, source.geometry_binding,
                   np.zeros(source.volume.shape, dtype=np.uint8),
                   cursor=[int(s // 2) for s in source.volume.shape],
                   patient_id=ident[0] if ident is not None else '',
                   patient_issuer=ident[1] if ident is not None else getattr(source, 'patient_issuer', ''))


@dataclass
class StudyDocument:
    study_uid: str
    series: dict[str, SeriesRecord] = field(default_factory=dict)
    document_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    revision: int = 0
    saved_revision: int = 0
    history: EditHistory = field(default_factory=EditHistory)
    project_path: str | None = None
    saved_at: str = ''
    registrations: dict = field(default_factory=dict)
    registration_links: dict = field(default_factory=dict)
    recovery: dict | None = None
    patient_id: str | None = None
    patient_issuer: str | None = None
    on_change: Callable | None = field(default=None, repr=False, compare=False)

    @property
    def patient_identity(self) -> tuple[str, str | None] | None:
        if isinstance(self.patient_id, str) and self.patient_id.strip():
            issuer = self.patient_issuer.strip() if isinstance(self.patient_issuer, str) else None
            return (self.patient_id.strip(), issuer)
        return None

    def notify_changed(self):
        if self.on_change is not None:
            self.on_change(self)

    def edit_mask(self, series_uid, indices, value, *, view_plane=None, **kwargs):
        command = mask_command(self, series_uid, indices, value, **kwargs)
        return self.history.commit(self, replace(command, view_plane=view_plane) if command else None)

    def edit_annotations(self, series_uid, annotations, *, view_plane=None, **kwargs):
        command = annotations_command(self, series_uid, annotations, **kwargs)
        return self.history.commit(self, replace(command, view_plane=view_plane) if command else None)

    def undo(self):
        return self.history.undo(self)

    def add_ai_result(self, series_uid, mask, confidence, provenance, **kwargs):
        return add_ai_result(self, series_uid, mask, confidence, provenance, **kwargs)

    def ingest_candidate_mask(self, series_uid, card, candidate, *,
                              request=None, prepared=None, confidence=None):
        """校验 candidate_mask_admission 与来源/几何/摘要绑定后，作为只读病灶候选图层接入（绝不自动采用）。"""
        from tumor_model_admission import CandidateAdmissionError, qualify_bound_candidate_mask

        record = self.series.get(series_uid)
        if (record is None or record.source is None or not record.source_binding
                or record.source_binding != record.source.source_binding
                or record.geometry_binding != record.source.geometry_binding):
            raise CandidateAdmissionError(('source_binding',))
        bound = qualify_bound_candidate_mask(
            card, candidate, record.source, request=request, prepared=prepared
        )
        version = self.add_ai_result(
            series_uid, bound.mask_zyx, confidence, bound.provenance, kind='lesion'
        )
        return version, bound

    def adopt_ai_result(self, series_uid, version, **kwargs):
        return self.history.commit(self, adopt_ai_command(self, series_uid, version, **kwargs))

    def replace_mask(self, series_uid, mask, confidence, *, view_plane=None, **kwargs):
        command = replace_mask_command(self, series_uid, mask, confidence, **kwargs)
        return self.history.commit(self, replace(command, view_plane=view_plane) if command else None)

    def create_lesion_layer(self, series_uid, **kwargs):
        command = self.history.commit(self, create_lesion_command(self, series_uid, **kwargs))
        return command.created_layer['layer_id']

    def add_registration(self, result, *, expected_revision=None):
        if expected_revision is not None and expected_revision != self.revision:
            raise ValueError('Registration callback belongs to a stale input revision')
        if result.result_id in self.registrations:
            raise ValueError('Registration result versions are immutable')
        payload = result.to_dict()
        validate_registration_state({result.result_id: payload}, {}, self.series, require_connected=True)
        result_matrix(result, self.series[result.moving_sid].source, self.series[result.fixed_sid].source,
                      allow_candidate=True)
        self.registrations[result.result_id] = payload
        self.revision += 1; self.notify_changed()

    def adopt_registration(self, result_id):
        return self.history.commit(self, adopt_registration_command(self, result_id))

    def attach_sources(self, sources):
        """先检查全部候选（含检查、发号机构与患者身份）再接入；已有来源或患者错配不能造成部分替换。"""
        sources = tuple(sources)
        if not sources:
            return
        proposed = []
        seen = set()
        raw_pairs = set()
        issuers = {record.patient_issuer for record in self.series.values()
                   if record.patient_issuer is not None and (record.patient_id or record.patient_issuer)}
        anonymous_issuers = {}
        for source in sources:
            if source.study_uid != self.study_uid:
                raise ValueError('Cannot attach another Study to this document')
            datasets = getattr(source, 'datasets', None) or ()
            if datasets:
                ds_pairs = {_patient_identity_pair(ds) for ds in datasets}
                if len(ds_pairs) != 1:
                    raise ValueError('A series cannot mix multiple patients')
                raw_pair = next(iter(ds_pairs))
            else:
                raw_pair = (
                    str(getattr(source, 'patient_id', '') or '').strip(),
                    str(getattr(source, 'patient_issuer', '') or '').strip(),
                )
            identity = raw_pair if raw_pair[0] else None
            uid = source.series_uid or f'unbound-{uuid.uuid4().hex}'
            if uid in seen:
                raise ValueError('Duplicate SeriesInstanceUID in candidate document')
            seen.add(uid)
            existing = self.series.get(uid)
            if existing is not None and (not existing.source_binding
                    or existing.source_binding != source.source_binding
                    or existing.geometry_binding != source.geometry_binding):
                raise ValueError('Source identity or geometry changed; existing annotations retained')
            if raw_pair[0] or raw_pair[1]:
                issuers.add(raw_pair[1])
            if existing is not None:
                if existing.patient_id == '' and raw_pair[0]:
                    raise ValueError('PatientID conflicts with the explicitly anonymous series')
                # Older writers omitted both an empty and an unknown anonymous issuer.
                # An incoming nonempty issuer cannot establish which one was saved.
                if (existing.patient_issuer is not None and existing.patient_issuer != raw_pair[1]) or (
                        existing.patient_id == '' and existing.patient_issuer is None and raw_pair[1]):
                    raise ValueError('Series issuer does not match the saved issuer')
            if not raw_pair[0] and raw_pair[1]:
                anonymous_issuers[uid] = raw_pair[1]
            if existing is not None and existing.patient_identity is not None:
                if identity is None:
                    raise ValueError('Series PatientID does not match the study document patient')
                merge_patient_identities((existing.patient_identity, identity))
                if existing.patient_issuer is None and not existing.geometry_binding:
                    raise ValueError('Completing a legacy issuer requires full source geometry')
            # Only legacy records on their exact original grid may join identified series without an ID.
            legacy_unknown = (existing is not None and existing.patient_id is None
                              and identity is None and existing.geometry_binding is not None)
            if not legacy_unknown:
                raw_pairs.add(raw_pair)
            proposed.append((uid, source, existing, identity))
        # A partially proven anonymous series keeps the same constraints across separate calls.
        for uid, record in self.series.items():
            if (uid not in seen and record.source is not None and record.patient_identity is None
                    and (record.patient_id is not None or record.geometry_binding is None)):
                raw_pairs.add(('', record.patient_issuer or ''))
        if len(raw_pairs) > 1 or len(issuers) > 1:
            raise ValueError('A study document cannot mix series from multiple patients')
        if (self.series and not any(record.source is not None for record in self.series.values())
                and not any(existing is not None for _, _, existing, _ in proposed)):
            raise ValueError('Reconnect an existing project series before attaching new series')
        established = [self.patient_identity] + [record.patient_identity for record in self.series.values()]
        incoming = [identity for _, _, _, identity in proposed]
        if any(identity is not None for identity in established) and any(not pid for pid, _ in raw_pairs):
            raise ValueError('Series PatientID does not match the study document patient')
        resolved_identity = merge_patient_identities(established + incoming)
        has_new_series = any(existing is None for _, _, existing, _ in proposed)
        total_series_count = len(set(self.series) | {uid for uid, _, _, _ in proposed})
        if has_new_series and total_series_count > 1:
            replacements = {uid: identity for uid, _, existing, identity in proposed if existing is not None}
            effective = [replacements.get(uid, record.patient_identity) for uid, record in self.series.items()]
            effective.extend(identity for _, _, existing, identity in proposed if existing is None)
            if any(identity is None or identity[1] is None for identity in effective):
                raise ValueError('Reconnect existing project series with proven patient identity before adding series')
        identity_changed = False
        if resolved_identity is not None:
            identity_changed = (self.patient_id, self.patient_issuer) != resolved_identity
            self.patient_id, self.patient_issuer = resolved_identity
        elif not self.series:
            self.patient_id, self.patient_issuer = '', ''
        for uid, source, existing, identity in proposed:
            if existing is None:
                self.series[uid] = SeriesRecord.from_source(source)
                self.revision += 1
            else:
                existing.source = source
                if identity is not None and (existing.patient_id, existing.patient_issuer) != identity:
                    existing.patient_id, existing.patient_issuer = identity
                    identity_changed = True
                elif uid in anonymous_issuers and existing.patient_issuer != anonymous_issuers[uid]:
                    existing.patient_issuer = anonymous_issuers[uid]
                    identity_changed = True
                # 原 DICOM 也缺 PatientID 时，保留旧记录未知字段；
                # 精确来源重连不能把它转换成新格式的显式空编号。
        if identity_changed and not has_new_series:
            self.revision += 1
        if has_new_series or identity_changed:
            self.notify_changed()


def read_series_directory(path) -> ReadResult:
    """读盘、解码和校验全部发生在独立候选中，调用方决定何时接入主文档。"""
    paths = []
    for root, dirs, files in os.walk(path):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
        paths.extend(os.path.join(root, name) for name in sorted(files) if not name.startswith('.'))

    def read_one(filename):
        try:
            return pydicom.dcmread(filename)
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=min(16, (os.cpu_count() or 4) * 2)) as pool:
        datasets = [ds for ds in pool.map(read_one, paths) if ds is not None and 'PixelData' in ds]
    warnings = []
    supported = [ds for ds in datasets if is_supported_classic_image(ds)]
    unsupported = len(datasets) - len(supported)
    if unsupported:
        warnings.append(f'{unsupported} unsupported images (requires Classic single-frame CT/MR)')
    if len(supported) > 1 and any(not _uid(ds, 'SeriesInstanceUID') for ds in supported):
        return ReadResult((), (*warnings, 'Multiple source frames require SeriesInstanceUID'))
    groups = defaultdict(list)
    for ds in supported:
        groups[(_uid(ds, 'StudyInstanceUID'), _uid(ds, 'SeriesInstanceUID'))].append(ds)
    candidates = []
    for group in groups.values():
        if len({_patient_identity_pair(ds) for ds in group}) > 1:
            warnings.append('Invalid series: A series cannot mix multiple patients')
            continue
        # 保留旧 reader 的可解码主矩阵预览语义；被舍弃帧有明确告警，来源摘要只绑定实际帧。
        shapes = defaultdict(list)
        for ds in group:
            try:
                raw = ds.pixel_array
                if raw.ndim != 2:
                    raise ValueError('not a single 2D frame')
                shapes[raw.shape].append(ds)
            except Exception as exc:
                warnings.append(f'Undecodable frame: {type(exc).__name__}')
        if not shapes:
            continue
        selected = max(shapes.values(), key=len)
        if len(shapes) > 1:
            warnings.append(f'Mixed matrices: retained {len(selected)} of {sum(map(len, shapes.values()))} frames')
        try:
            candidates.append(SeriesVolume.from_datasets(selected))
        except (ValueError, TypeError, OverflowError) as exc:
            warnings.append(f'Invalid series: {exc}')
    if not candidates:
        warnings.append('No decodable Classic CT/MR series found')
    return ReadResult(tuple(candidates), tuple(warnings))
