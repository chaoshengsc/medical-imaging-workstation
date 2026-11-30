"""Named object editing, propagation preview and source-bound fat measurements."""

import os
import subprocess
import sys
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from math import prod
from pathlib import Path

import numpy as np
from PySide6.QtCore import QCoreApplication, QEventLoop, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QImage, QKeySequence, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QRubberBand,
    QSlider,
    QVBoxLayout,
)
from skimage.draw import polygon

import mpr_geometry
from ai_engine import _MAX_RESAMPLED_VOXELS, HAS_ONNX, TARGET_SPACING, AutoAIEngineThread
from annotation_state import restore_object_command
from constants import MANUAL_TRACK_LABEL, MODEL_PATH
from workstation_ui.object_masks import (
    _valid_hu_samples,
    export_object,
    fat_mask,
    propagate_seed,
    slice_statistics,
)
from workstation_ui.renal_tracking import (
    propagate_renal_ct,
    propose_renal_with_reference,
    renal_model_spacing,
    renal_search_window_contacts,
    renal_source_ready,
)

# Graph and external data verified for the workstation's organ label contract.
_ORGANS_GRAPH_SHA256 = "360b7b97765d1582ce0a83e1381e00228a63833647553149bbbd5a9ffb61809e"
_ORGANS_WEIGHTS_SHA256 = "0b96b9d1129129c3b0c3f4d761cdc26a3e52d607977c07336b893b88bfd312ce"
_RENAL_MODEL_PATH_SETTING = "renal/localOrganModelPath"


def _verified_renal_model(path):
    graph = Path(path)
    if graph.name != "organs.onnx":
        return False
    try:
        for file, expected in ((graph, _ORGANS_GRAPH_SHA256),
                               (graph.with_suffix(".onnx.data"), _ORGANS_WEIGHTS_SHA256)):
            digest = sha256()
            with file.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest() != expected:
                return False
    except OSError:
        return False
    return True


def _available_renal_model_memory():
    try:
        if sys.platform == "win32":
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return int(stat.ullAvailPhys)
            return 4 * 1024**3
        if sys.platform == "darwin":
            report = subprocess.check_output(["/usr/bin/vm_stat"], text=True, timeout=1)
            reclaimable = {"Pages free", "Pages inactive", "Pages speculative"}
            pages = sum(int(value.strip().rstrip(".")) for line in report.splitlines()
                        for key, _, value in (line.partition(":"),) if key in reclaimable)
            return pages * os.sysconf("SC_PAGE_SIZE")
        if sys.platform.startswith("linux"):
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
        return min(os.sysconf("SC_AVPHYS_PAGES"), os.sysconf("SC_PHYS_PAGES")) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, subprocess.SubprocessError):
        return 4 * 1024**3


def _renal_model_grid_fits(shape, spacing_zyx, available_bytes):
    # Match the engine's near-training-spacing bypass and target dimension rounding.
    scale = tuple(s / TARGET_SPACING for s in spacing_zyx)
    native = prod(shape)
    target = (native if all(abs(value - 1.) < .05 for value in scale) else
              prod(max(1, round(size * value)) for size, value in zip(shape, scale, strict=True)))
    # Native CT needs normalization and output buffers. The main working set scales
    # with the inference grid (about 8.8 GB at 61M voxels in the organ engine).
    estimate = 12 * native + 150 * target + 1024**3
    return target <= _MAX_RESAMPLED_VOXELS and estimate <= available_bytes


@dataclass(frozen=True)
class _BoundRenalReference:
    source: object
    patient_identity: tuple[str, str] | None
    source_digest: str
    geometry_binding: dict
    labels: np.ndarray

    @classmethod
    def from_worker(cls, source, labels):
        if labels.dtype != np.uint8 or labels.shape != source.volume.shape or labels.max(initial=0) > 24:
            return None
        labels.flags.writeable = False
        return cls(source, source.patient_identity, source.source_binding["digest"], deepcopy(source.geometry_binding), labels)

    def matches(self, source):
        return (self.source is source and bool(source.source_binding) and self.patient_identity == source.patient_identity
                and self.source_digest == source.source_binding["digest"]
                and self.geometry_binding == source.geometry_binding)


def _source_slice_runs(indices):
    return [group for group in np.split(indices, np.flatnonzero(np.diff(indices) != 1) + 1) if len(group)]


def _source_slice_labels(groups):
    return ", ".join(str(g[0] + 1) if len(g) == 1 else f"{g[0] + 1}–{g[-1] + 1}" for g in groups)


def _renal_search_window_contact_runs(candidate, seed_index, proposed, affine):
    return _source_slice_runs(renal_search_window_contacts(candidate, seed_index, proposed, affine))


@dataclass
class _AlternatePropagation:
    mask: np.ndarray
    available: np.ndarray
    note: str
    selected: bool = False
    optional_slices: np.ndarray | None = None


@dataclass
class _TerminalReviewNavigation:
    entries: list[tuple[bool, int, str]]
    manual_slice: int | None = None


def _renal_optional_preview(mask, occupied, planes, *, label):
    """Validate optional source planes without allocating or editing a volume."""
    optional = np.zeros(len(mask), dtype=bool)
    overlays = {}
    for index, plane in planes:
        if (not 0 <= index < len(mask) or occupied[index] or optional[index]
                or mask[index].any() or plane.shape != mask.shape[1:]
                or plane.dtype != np.uint8 or not plane.any()
                or np.any((plane != 0) & (plane != label))):
            continue
        overlays[index] = plane
        optional[index] = True
    return overlays, optional


def _renal_candidate_indices(mask, included, overlays):
    """Return native voxel indices for accepted slices, including sparse overlays."""
    plane_size = mask.shape[1] * mask.shape[2]
    return np.concatenate([
        np.flatnonzero(overlays.get(k, mask[k])) + int(k) * plane_size
        for k in np.flatnonzero(included)
    ])


def _upper_renal_disagreement(assisted, local, seed_index, occupied, affine):
    axes = affine[:3, :3]
    pitch = np.linalg.norm(axes[:, 2])
    area = np.linalg.norm(np.cross(axes[:, 0], axes[:, 1]))
    step = 1 if axes[2, 2] > 0 else -1
    upper = np.arange(seed_index + step, len(assisted) if step > 0 else -1, step)
    occupied_at = np.flatnonzero(occupied[upper])
    if occupied_at.size:
        upper = upper[:occupied_at[0]]
    spans = []
    for mask in (assisted, local):
        nonempty = np.flatnonzero(np.any(mask, axis=(1, 2))[upper])
        spans.append(int(nonempty[-1]) if nonempty.size else -1)
    ends = tuple(int(upper[pos]) if pos >= 0 else seed_index for pos in spans)
    start = max(0, min(spans) - int(np.ceil(15. / pitch)))
    disputed = []
    for k in upper[start:max(spans) + 1]:
        a, b = assisted[k] != 0, local[k] != 0
        difference = np.count_nonzero(a ^ b)
        if difference * area >= 12. and 4 * difference >= np.count_nonzero(a | b):
            disputed.append(int(k))
    return ends, disputed


class _PropagationSlices:
    def __init__(self, available, optional=None):
        self.optional = np.zeros_like(available) if optional is None else optional.copy()
        self.available = available | self.optional
        self.defaults = available & ~self.optional
        self.checked = self.defaults.copy()
        self.first, self.last = 0, len(available) - 1

    def update(self, included):
        included[:] = False
        selected = slice(self.first, self.last + 1)
        included[selected] = self.checked[selected]


class FatReviewImage(QLabel):
    """Map a review rectangle on the displayed pixmap back to its native slice."""
    region_selected = Signal(int, int, int, int)

    def __init__(self, shape):
        super().__init__()
        self.source_shape = shape
        self.editing = False
        self.start = None
        self.band = QRubberBand(QRubberBand.Rectangle, self)

    def image_rectangle(self):
        size = self.pixmap().deviceIndependentSize().toSize()
        rect = QRect(0, 0, size.width(), size.height())
        rect.moveCenter(self.contentsRect().center())
        return rect

    def mousePressEvent(self, event):
        point = event.position().toPoint()
        if self.editing and event.button() == Qt.LeftButton and self.image_rectangle().contains(point):
            self.start = point
            self.band.setGeometry(QRect(point, point))
            self.band.show()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.start is not None:
            self.band.setGeometry(QRect(self.start, event.position().toPoint()).normalized())
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.start is None or event.button() != Qt.LeftButton:
            return super().mouseReleaseEvent(event)
        rect = self.image_rectangle()
        selected = QRect(self.start, event.position().toPoint()).normalized().intersected(rect)
        self.start = None
        self.band.hide()
        if selected.isEmpty():
            return
        h, w = self.source_shape
        x0 = (selected.left() - rect.left()) * w // rect.width()
        y0 = (selected.top() - rect.top()) * h // rect.height()
        # Include the full source area of the last display pixel when downsampling.
        x1 = min(w, ((selected.right() - rect.left() + 1) * w + rect.width() - 1) // rect.width())
        y1 = min(h, ((selected.bottom() - rect.top() + 1) * h + rect.height() - 1) // rect.height())
        self.region_selected.emit(y0, y1, x0, x1)


class ObjectToolsMixin:
    def _build_object_controls(self, edit, results):
        self.btn_style_object = QPushButton()
        self.btn_style_object.clicked.connect(self._style_object)
        edit.addWidget(self.btn_style_object)
        row = QHBoxLayout()
        self.btn_outline_object = QPushButton()
        self.btn_outline_object.setCheckable(True)
        self.btn_outline_object.clicked.connect(self._toggle_outline)
        self.btn_pick_object = QPushButton()
        self.btn_pick_object.setCheckable(True)
        self.btn_pick_object.toggled.connect(self._toggle_pick)
        self.pick_object_action = QAction(self)
        self.pick_object_action.setShortcut(QKeySequence("S"))
        self.pick_object_action.triggered.connect(self.btn_pick_object.click)
        self.addAction(self.pick_object_action)
        row.addWidget(self.btn_outline_object)
        row.addWidget(self.btn_pick_object)
        edit.addLayout(row)
        self.btn_propagate = QPushButton()
        self.btn_propagate.clicked.connect(self._propagate_object)
        edit.addWidget(self.btn_propagate)
        self.btn_track_renal = QPushButton()
        self.btn_track_renal.clicked.connect(lambda: self._propagate_object(renal=True))
        edit.addWidget(self.btn_track_renal)
        self.btn_track_renal_with_model = QPushButton()
        self.btn_track_renal_with_model.clicked.connect(lambda: self._propagate_object(renal=True, use_model=True))
        edit.addWidget(self.btn_track_renal_with_model)
        self._renal_reference = None
        self._renal_model_worker = None
        self.btn_export_object = QPushButton()
        self.btn_export_object.clicked.connect(self._export_selected_object)
        edit.addWidget(self.btn_export_object)
        self.btn_import_object = QPushButton()
        self.btn_import_object.clicked.connect(self._import_object_bundle)
        edit.addWidget(self.btn_import_object)
        self.fat_soft_tissue = QCheckBox()
        results.addWidget(self.fat_soft_tissue)
        self.btn_fat = QPushButton()
        self.btn_fat.clicked.connect(self._show_fat)
        results.addWidget(self.btn_fat)

    def _refresh_object_controls(self, record, layer, connected):
        e = self.is_english
        enabled = bool(connected and record.source.affine is not None)
        editable = enabled and layer is not None and not layer.readonly and layer.kind == "lesion"
        tracking = editable and renal_source_ready(record.source)
        model_geometry = tracking and renal_model_spacing(record.source.affine) is not None
        if self._renal_reference is not None and (not connected or self._renal_reference.source is not record.source):
            self._renal_reference = None
        for button, condition, en, zh in (
            (self.btn_style_object, editable, "Object name and color", "对象名称与颜色"),
            (self.btn_outline_object, editable, "Outline object", "圈画对象"),
            (self.btn_pick_object, enabled, "Pick object (S)", "点选对象 (S)"),
            (self.btn_import_object, enabled and layer is not None and not layer.readonly,
             "Resume object from folder…", "从对象文件夹继续标注…"),
            (self.btn_propagate, editable, "Extend from an annotated slice…", "从已有层扩展分割…"),
            (self.btn_track_renal, tracking, "Track kidney on CT…", "跟踪肾脏（CT）…"),
            (self.btn_track_renal_with_model, model_geometry,
             "Track kidney with local model…", "用本机模型辅助跟踪肾脏…"),
            (
                self.btn_export_object,
                editable,
                "Export selected object by slice…",
                "导出选中对象及逐层文件…",
            ),
            (
                self.btn_fat,
                enabled and record.source.modality == "CT" and record.source.geometry.hu_calibrated,
                "CT fat candidates and measurements…",
                "CT 脂肪分割与测量…",
            ),
        ):
            button.setText(en if e else zh)
            button.setEnabled(condition)
            if not condition and button.isChecked():
                button.setChecked(False)
                if button is self.btn_outline_object:
                    self.tool_btns["btn_ptr"].click()
        self.pick_object_action.setEnabled(enabled)
        self.btn_new_lesion.setText("New annotation object" if e else "新建标注对象")
        self.btn_new_lesion.setEnabled(enabled and self._display_layer_id is None)
        self.fat_soft_tissue.setText("Soft tissue only (exclude identifiable marrow)" if e else "仅量测软组织脂肪（排除可辨骨髓）")
        self.fat_soft_tissue.setEnabled(self.btn_fat.isEnabled())
        self.fat_soft_tissue.setToolTip(
            "Exclude identifiable marrow and some gas and body-surface partial-volume rims."
            if e else "排除可辨骨髓及部分含气腔和体表的界面混合候选。"
        )
        self.btn_fat.setToolTip(
            "Requires calibrated CT and a verified source grid."
            if e
            else "需要具有 HU 标定和完整来源空间的 CT。"
        )
        self.btn_undo.setEnabled(
            bool(connected and self._display_layer_id is None and len(self.study_document.history))
        )

    @staticmethod
    def _next_object_color(record):
        used = {item.color_hex for item in record.layers.values()}
        colors = ["#ff745f", "#34cfc0", "#ffd052", "#7e9aff", "#e887d4", "#a3d36b"]
        return next(
            (color for color in colors if color not in used),
            colors[len(record.layers) % len(colors)],
        )

    def _visible_object_masks(self):
        doc = self.study_document
        record = doc.series.get(self.active_series_uid) if doc is not None else None
        if record is None:
            return self.volume_mask, ()
        if self._display_layer_id is not None:
            return record.layers[self._display_layer_id].mask, ()
        layers = [
            layer for layer in record.layers.values() if layer.color_hex and not layer.readonly
        ]
        layers.sort(key=lambda layer: layer.layer_id == record.active_layer_id)
        return self.volume_mask, layers

    def _object_context(self):
        doc = self.study_document
        if (
            self.recon_mode_active
            or self.compare_mode_active
            or doc is None
            or self.active_series_uid not in doc.series
        ):
            raise ValueError("请先在阅片模式打开来源序列 / Open a source series first")
        record = doc.series[self.active_series_uid]
        if (
            record.source is None
            or record.source is not self._active_source
            or not record.source_binding
            or record.source_binding != record.source.source_binding
            or record.source.affine is None
            or record.geometry_binding != record.source.geometry_binding
        ):
            raise ValueError("来源或几何未验证 / Unverified source or geometry")
        layer = record.layers[self._display_layer_id or record.active_layer_id]
        return doc, record, layer

    def _context_matches(self, doc, record, layer, revision):
        try:
            live_doc, live_record, live_layer = self._object_context()
        except ValueError:
            return False
        return (
            live_doc is doc
            and live_record is record
            and live_layer is layer
            and doc.revision == revision
        )

    def _style_object(self):
        doc, record, layer = self._object_context()
        if layer.readonly or layer.kind != "lesion":
            return
        rev = doc.revision
        dialog = QDialog(self)
        dialog.setWindowTitle(self.btn_style_object.text())
        lay = QVBoxLayout(dialog)
        name = QLineEdit(layer.display_name)
        name.setMaxLength(80)
        name.setPlaceholderText("Left eye" if self.is_english else "例如：左眼球")
        lay.addWidget(name)
        color = QColor(layer.color_hex or self._next_object_color(record))
        choose = QPushButton()

        def paint():
            choose.setText(("Color " if self.is_english else "颜色 ") + color.name())
            choose.setStyleSheet(f"border: 3px solid {color.name()};")

        def pick():
            nonlocal color
            picked = QColorDialog.getColor(color, dialog)
            if picked.isValid():
                color = picked
                paint()

        paint()
        choose.clicked.connect(pick)
        lay.addWidget(choose)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        lay.addWidget(buttons)
        if dialog.exec() and self._context_matches(doc, record, layer, rev):
            layer.display_name = name.text().strip()
            layer.color_hex = color.name()
            doc.revision += 1
            doc.notify_changed()
            self._sync_committed_edit()

    def _toggle_pick(self, on):
        if on:
            self.clinical_sections.setCurrentIndex(1)
            self._cancel_view_interactions()
            self.statusBar().showMessage(
                "Pick an object · Esc to resume editing" if self.is_english else "点选标注对象，按 Esc 返回原工具"
            )
        else:
            self.statusBar().clearMessage()
        for vd in self.views.values():
            vd["view"].object_pick_mode = on

    def _toggle_outline(self, on):
        if on:
            self.tool_btns["btn_drw"].click()
            self.btn_outline_object.setChecked(True)
        else:
            self.tool_btns["btn_ptr"].click()

    def _pick_object_at(self, vid, pos):
        if not self.btn_pick_object.isChecked():
            return
        doc, record, layer = self._object_context()
        rev = doc.revision
        vd = self.views[vid]
        xy = vd["view"].get_real_coordinates(pos)
        if not xy or vd["cb_proj"].currentIndex() or not vd["chk_anno"].isChecked():
            self.statusBar().showMessage(
                "Select in a visible single slice / 请在显示标注的单层视图点选", 4000
            )
            return
        mapping = vd.get("patient_plane")
        voxel = (
            mapping.scene_to_voxel(*xy)
            if mapping is not None
            else mpr_geometry.hover_to_voxel(
                vd["plane"], *xy, self.current_3d_pos, record.source.volume.shape
            )
        )
        if voxel is None:
            return
        shown = (
            [layer]
            if layer.readonly
            else [
                item
                for item in record.layers.values()
                if not item.readonly and (item.color_hex or item is layer)
            ]
        )
        hits = [
            item
            for item in shown
            if item.mask[tuple(voxel)]
            and (item.color_hex or int(item.mask[tuple(voxel)]) not in self._hidden_organs)
        ]
        if not hits:
            self.statusBar().showMessage("No object at this pixel / 此处没有标注对象", 3000)
            return
        hit = hits[0]
        if len(hits) > 1:
            choices = [
                f"{i + 1} · {self.cb_layers.itemText(self.cb_layers.findData(item.layer_id))}"
                f" · {item.color_hex or 'LUT'} · {(item.lesion_id or item.layer_id)[:8]}"
                for i, item in enumerate(hits)
            ]
            choice, ok = QInputDialog.getItem(
                self,
                self.btn_pick_object.text(),
                "Overlapping objects / 重叠对象",
                choices,
                0,
                False,
            )
            if not ok:
                self.btn_pick_object.setChecked(False)
                return
            if not self._context_matches(doc, record, layer, rev):
                return
            hit = hits[choices.index(choice)]
        self.btn_pick_object.setChecked(False)
        self.cb_layers.setCurrentIndex(self.cb_layers.findData(hit.layer_id))

    def _fill_object_outline(self, data, vd, context):
        doc, record, layer = self._object_context()
        if (
            not context
            or context["document_id"] != doc.document_id
            or context["layer_id"] != layer.layer_id
            or context["series_uid"] != self.active_series_uid
            or layer.kind != "lesion"
            or layer.readonly
        ):
            return
        pts = np.asarray(data["points"], float)
        pix = vd["view"].image_item.pixmap()
        rr, cc = polygon(pts[:, 1] - 0.5, pts[:, 0] - 0.5, shape=(pix.height(), pix.width()))
        mapping = context["mapping"]
        if mapping is None:
            indices = np.ravel_multi_index(
                (np.full(rr.shape, context["cursor"][0]), rr, cc), record.source.volume.shape
            )
        else:
            voxels = [
                v
                for y, x in zip(rr, cc, strict=True)
                if (v := mapping.scene_to_voxel(x, y)) is not None
            ]
            if not voxels:
                return
            indices = np.ravel_multi_index(np.asarray(voxels).T, record.source.volume.shape)
        label = (
            1
            if np.any(layer.mask == 1) and not np.any(layer.mask == MANUAL_TRACK_LABEL)
            else MANUAL_TRACK_LABEL
        )
        if doc.edit_mask(
            self.active_series_uid,
            indices,
            label,
            layer_id=layer.layer_id,
            cursor=context["cursor"],
            view_plane=vd["plane"],
            description="Outline object",
        ):
            self._stop_ai_for_manual_edit()
            self._sync_committed_edit()

    def _write_bundle(self, source, mask, name, details, valid):
        directory = QFileDialog.getExistingDirectory(self, "Choose export folder / 选择导出目录")
        if not directory:
            return
        if not valid():
            self.statusBar().showMessage(
                "The selection changed. Reopen export for the current object." if self.is_english
                else "选择已改变，请从当前对象重新导出。", 5000
            )
            return
        try:
            path = export_object(directory, source, mask, name, details=details)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Export / 导出", str(exc))
            return
        QMessageBox.information(self, "Export / 导出", str(path))

    def _export_selected_object(self):
        doc, record, layer = self._object_context()
        if layer.readonly or layer.kind != "lesion":
            return
        self._write_bundle(
            record.source,
            layer.mask,
            layer.display_name or layer.layer_id,
            dict(layer_id=layer.layer_id, lesion_id=layer.lesion_id, color=layer.color_hex),
            partial(self._context_matches, doc, record, layer, doc.revision),
        )

    def _import_object_bundle(self):
        from workstation_ui.object_bundle import patient_fields, read_object_bundle

        doc, record, active = self._object_context()
        if active.readonly:
            return False
        revision = doc.revision
        source = record.source
        title = self.btn_import_object.text()
        directory = QFileDialog.getExistingDirectory(self, title)
        if not directory or not self._context_matches(doc, record, active, revision):
            return False
        try:
            mask, meta = read_object_bundle(directory, source)
            matches = [item for item in record.layers.values() if not item.readonly
                       and item.kind == "lesion" and item.lesion_id == meta["lesion_id"]]
            if len(matches) > 1:
                raise ValueError("对象身份不唯一 / Ambiguous object identity")
            target = matches[0] if matches else None
            if "bundle_schema" not in meta:
                # Legacy folders did not record patient fields. A pre-existing object
                # in the original patient-bound project supplies the missing link.
                if (target is None or target.layer_id != meta["layer_id"]
                        or (record.patient_id, record.patient_issuer) != patient_fields(source)):
                    raise ValueError("请打开原患者工程中对应的对象，再恢复旧文件夹或重新导出新版。"
                                     " / Open the original patient project and matching object for a legacy folder.")
            same_mask = target is not None and np.array_equal(target.mask, mask)
            if target is not None and not same_mask and target.mask.any():
                name = target.display_name or target.layer_id
                ok = QMessageBox.question(
                    self, title,
                    f"Restore the saved segmentation of {name}? Undo is available." if self.is_english
                    else f"用文件夹中的分割恢复「{name}」？可一次撤销。",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
                )
                if ok != QMessageBox.Yes:
                    return False
            if source is not record.source or not self._context_matches(doc, record, active, revision):
                return False
            self._cancel_view_interactions()
            if same_mask:
                record.active_layer_id = target.layer_id
            else:
                command = restore_object_command(doc, self.active_series_uid, meta, mask, tuple(self.current_3d_pos))
                doc.history.commit(doc, command)
                record.active_layer_id = target.layer_id if target is not None else command.layer_id
                self._mask_cache_clear_requested = False
                self._stop_ai_for_manual_edit()
            self._display_layer_id = None
            self._sync_committed_edit()
            self.statusBar().showMessage(
                f"Ready to edit · {meta['name']}" if self.is_english else f"已恢复，继续标注 · {meta['name']}", 5000
            )
            return True
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, title, str(exc))
            return False

    def _renal_reference_for_source(self, source, current):
        """Run the existing CPU model without changing the organ layer or its history."""
        reference = self._renal_reference
        if reference is not None and reference.matches(source):
            return reference, ""
        self._renal_reference = None
        e = self.is_english
        edition = getattr(self, "edition", None)
        if edition is not None and not edition.enable_ai_organ:
            return None, ("Organ ONNX runtime is excluded in this edition."
                          if e else "当前版本未包含器官 AI 模型，将使用经典轮廓追踪。")
        spacing = renal_model_spacing(source.affine)
        if not HAS_ONNX or spacing is None:
            return None, ("Model runtime or orientation unavailable." if e else "当前方向或模型运行环境不支持。")
        workers = (self._renal_model_worker, self.ai_thread)
        if any(worker is not None and worker.isRunning() for worker in workers):
            return None, ("The local organ model is busy." if e else "本机器官模型正在运行。")
        spacing_zyx = tuple(spacing[::-1])
        if not _renal_model_grid_fits(source.volume.shape, spacing_zyx, _available_renal_model_memory()):
            return None, ("This CT exceeds the local model grid or memory budget."
                          if e else "此 CT 超过本机模型的网格或可用内存上限。")

        configured = self._project_settings.value(_RENAL_MODEL_PATH_SETTING, "", type=str)
        path = next((item for item in dict.fromkeys((configured, MODEL_PATH))
                     if item and _verified_renal_model(item)), None)
        if path is None:
            title = "Choose local organs.onnx and its companion weights" if self.is_english else "选择已有的 organs.onnx 及同目录权重"
            path, _ = QFileDialog.getOpenFileName(
                self, title, str(Path(configured or MODEL_PATH).parent), "ONNX (organs.onnx)"
            )
            if not current() or not path:
                raise InterruptedError
            if not _verified_renal_model(path):
                return None, ("The selected model files did not pass verification."
                              if e else "所选模型文件未通过核验。")
            path = str(Path(path).resolve())
            self._project_settings.setValue(_RENAL_MODEL_PATH_SETTING, path)
            self._project_settings.sync()
        source_signature = (source.patient_identity, source.source_binding["digest"], deepcopy(source.geometry_binding))
        progress = QProgressDialog(
            "Running the local CPU organ model…" if e else "正在运行本机 CPU 器官模型…",
            "Cancel" if e else "取消", 0, 100, self,
        )
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoReset(False)
        loop = QEventLoop(self)
        labels = None
        accepting = True
        stopped = False

        def finished(result, _elapsed):
            nonlocal labels
            if accepting and current() and not worker.used_fallback:
                labels = result
            if accepting:
                loop.quit()

        def update(done, total):
            if accepting and total:
                progress.setValue(min(99, round(100 * done / total)))

        def check_worker():
            nonlocal stopped
            if not current() or progress.wasCanceled():
                worker.cancel()
                loop.quit()
            elif not worker.isRunning():
                if stopped:
                    loop.quit()
                stopped = True

        worker = AutoAIEngineThread(
            source.volume, finished, model_path=path, spacing=spacing_zyx,
            progress_callback=update, failed_callback=lambda _reason: loop.quit() if accepting else None,
        )
        self._renal_model_worker = worker
        timer = QTimer()
        timer.setInterval(80)
        timer.timeout.connect(check_worker)
        progress.canceled.connect(check_worker)
        try:
            progress.setValue(0)
            if not current() or progress.wasCanceled():
                raise InterruptedError
            worker.start()
            timer.start()
            loop.exec()
            if progress.wasCanceled() or not current():
                raise InterruptedError
        finally:
            accepting = False
            timer.stop()
            if labels is None:
                worker.cancel()
            if not worker.isRunning():
                self._renal_model_worker = None
            progress.close()
            progress.deleteLater()
        if labels is not None and source_signature == (
            source.patient_identity, source.source_binding["digest"], source.geometry_binding
        ):
            self._renal_reference = _BoundRenalReference.from_worker(source, labels)
        if self._renal_reference is None:
            return None, ("The model did not return a verified label map." if e else "模型未返回可核验的标签图。")
        return self._renal_reference, ""

    def _propagate_object(self, *, renal=False, use_model=False):
        try:
            doc, record, layer = self._object_context()
        except ValueError:
            return
        if layer.readonly or layer.kind != "lesion":
            return
        revision = doc.revision
        button = self.btn_track_renal_with_model if use_model else (self.btn_track_renal if renal else self.btn_propagate)
        title = button.text()
        source = record.source
        if renal and not renal_source_ready(source):
            return

        def context_matches():
            return record.source is source and self._context_matches(doc, record, layer, revision)

        occupied = np.any(layer.mask, axis=(1, 2))
        empty_neighbour = np.zeros_like(occupied)
        empty_neighbour[1:] |= ~occupied[:-1]
        empty_neighbour[:-1] |= ~occupied[1:]
        anchors = np.flatnonzero(occupied & empty_neighbour)
        if not anchors.size:
            message = (
                "请先在一张来源切片圈画实心对象 / Outline an object on a source slice first"
                if not occupied.any()
                else "所有来源层都已有标注 / All source slices are already annotated"
            )
            QMessageBox.information(self, title, message)
            return
        current = int(self.current_3d_pos[0])
        z = int(anchors[np.argmin(abs(anchors - current))])
        if len(anchors) > 1:
            choices = [str(index + 1) for index in anchors]
            choice, ok = QInputDialog.getItem(
                self, title,
                "Start from source slice (existing slices are protected)" if self.is_english
                else "从哪一张来源切片开始？已有标注层均会保留。",
                choices, choices.index(str(z + 1)), False,
            )
            if not ok or not context_matches():
                return
            z = int(choice) - 1
        progress = None
        model_proposal = None
        try:
            reference, model_note = self._renal_reference_for_source(source, context_matches) if use_model else (None, "")
            if renal:
                e = self.is_english
                progress = QProgressDialog(
                    "Tracking kidney across slices…" if e else "正在逐层跟踪肾脏…",
                    "Cancel" if e else "取消", 0, len(source.volume), self,
                )
                progress.setWindowModality(Qt.WindowModal)
                progress.setMinimumDuration(300)
                progress.setAutoReset(False)

                def advance(step):
                    if progress.value() == step and progress.isVisible():
                        # Rechecking tail slices can leave the progress value unchanged.
                        QCoreApplication.processEvents()
                    else:
                        progress.setValue(step)
                    if progress.wasCanceled() or not context_matches():
                        raise InterruptedError

                if reference is not None and reference.matches(source):
                    model_proposal = propose_renal_with_reference(
                        source.volume, layer.mask, z, affine=source.affine,
                        organ_labels=reference.labels, progress=advance,
                    )
                    result = model_proposal.mask
                else:
                    result = propagate_renal_ct(source, layer.mask, z, progress=advance)
            else:
                result = propagate_seed(source.volume, layer.mask, z, affine=source.affine)
        except InterruptedError:
            return
        except ValueError as exc:
            QMessageBox.information(self, title, str(exc))
            return
        finally:
            if progress is not None:
                progress.close()
                progress.deleteLater()
        if not context_matches():
            return
        included = np.any(result, axis=(1, 2)) & ~occupied
        planes = model_proposal.optional_cap_planes if model_proposal is not None else ()
        seed_label = int(layer.mask[z].max())
        overlays, optional = _renal_optional_preview(result, occupied, planes, label=seed_label)
        alternate = None
        local_slices = None
        model_used = model_proposal is not None and model_proposal.used_model
        if model_used and model_proposal.local_mask is not None:
            local = model_proposal.local_mask
            if optional.any() or not np.array_equal(local, result):
                local_slices = np.any(local, axis=(1, 2)) & ~occupied
                local_optional = local_slices & optional
                local_slices &= ~local_optional
                local_note = "\nLocal tracking candidate." if self.is_english else "\n局部跟踪候选。"
                local_note = self._propagation_note(local, z, local_slices, source, layer, renal, local_note)
                alternate = _AlternatePropagation(local, local_slices, local_note, optional_slices=local_optional)

        review = _TerminalReviewNavigation([])
        if model_proposal is not None:
            for direction in (-1, 1):
                branch = np.array(sorted(
                    k for k in model_proposal.default_branch_slices if (k - z) * direction > 0
                ), dtype=int)
                if not branch.size:
                    continue
                upper = direction * source.affine[2, 2] > 0
                end = ("Upper end" if upper else "Lower end") if self.is_english else ("上端" if upper else "下端")
                ranges = _source_slice_labels(_source_slice_runs(branch))
                branch_note = (
                    f"{end}. Model-assisted source slices {ranges} include a CT-supported branch. "
                    "Check the proposed outlines against CT and deselect any slice you want to redraw."
                    if self.is_english else
                    f"{end}来源层 {ranges} 的模型辅助候选包含由 CT 支持的续接轮廓。请对照原片核对，"
                    "若需重画对应层，可先取消勾选。"
                )
                focus = int(branch[0] if direction > 0 else branch[-1])
                review.entries.append((upper, focus, branch_note))
            for terminal in model_proposal.terminal_review:
                entry = self._format_terminal_review(terminal, source.affine, z, local_slices)
                if not any(end == entry[0] for end, _, _ in review.entries):
                    review.entries.append(entry)
        if alternate is not None and not any(upper for upper, _, _ in review.entries):
            (model_end, local_end), disputed = _upper_renal_disagreement(result, alternate.mask, z, occupied, source.affine)
            if disputed:
                ranges = _source_slice_labels(_source_slice_runs(np.sort(disputed)))
                note = (
                    f"Upper end. Model-assisted stops at slice {model_end + 1}, local tracking at slice "
                    f"{local_end + 1}. Check source slices {ranges}. Apply can be undone to restore the seed."
                    if self.is_english else
                    f"上端候选中，模型辅助至第 {model_end + 1} 层，局部跟踪至第 {local_end + 1} 层。"
                    f"请核对来源层 {ranges}。采纳后可撤销回原种子。"
                )
                review.entries.append((True, disputed[0], note))
        if not (included | optional).any() and (alternate is None or not alternate.available.any()):
            QMessageBox.information(
                self, title, "未找到可信的相邻层延伸 / No supported extension"
            )
            return

        method_note = ""
        if model_used and model_proposal.used_competing_organ_trim:
            method_note = (
                "\nLocal tracking was checked against neighboring-organ model labels. "
                "Review the trimmed end on the original CT."
                if self.is_english else
                "\n使用邻近器官模型标签复核并修剪局部跟踪结果。请对照原片检查修剪末端。"
            )
        elif model_used and model_proposal.used_hypodense_lobe:
            method_note = (
                "\nThe organ labels had low overlap with the starting outline. The preview uses CT evidence "
                "and nearby organ labels to check the tracked region. Review both ends on the original CT."
                if self.is_english else
                "\n起始轮廓与器官标签重叠较低。本次候选根据 CT 和邻近器官标签复核跟踪范围。请对照原片检查两端。"
            )
        elif model_used:
            added, trimmed = len(model_proposal.added_slices), len(model_proposal.trimmed_slices)
            method_note = (f"\nLocal model: extended {added} slices and omitted {trimmed} tail slices."
                           if self.is_english else f"\n本机模型辅助续接 {added} 层，排除末端 {trimmed} 层。")
            if trimmed:
                omitted = _source_slice_labels(_source_slice_runs(np.asarray(model_proposal.trimmed_slices)))
                method_note += (f" Omitted source slices: {omitted}." if self.is_english else f" 省略来源层 {omitted}。")
        elif use_model:
            method_note = ("\nLocal tracking supplied this candidate."
                           if self.is_english else "\n本次候选由局部跟踪生成。")
            if model_note:
                method_note += " " + model_note
            elif model_proposal is not None:
                method_note += (
                    " The verified organ labels could not reliably support model assistance for this outline."
                    if self.is_english else
                    " 已核验的器官标签不足以为此起始轮廓提供可靠的模型辅助。"
                )
        msg = self._propagation_note(result, z, included, source, layer, renal, method_note)
        if self._preview_volume(source, result, z, title, msg, accept=True,
                                existing_slices=occupied, included=included, review_ends=renal,
                                alternate=alternate, terminal_review=review, optional_slices=optional,
                                optional_overlays=overlays):
            selected = included & ~occupied
            if selected.any() and context_matches():
                local_selected = alternate is not None and alternate.selected
                chosen = alternate.mask if local_selected else result
                description = "Propagate object"
                if model_used:
                    mode = "local tracking" if local_selected else "model-assisted"
                    if not local_selected and model_proposal.used_competing_organ_trim:
                        mode = "local tracking with model-assisted neighboring-organ trim"
                    if not local_selected and model_proposal.used_hypodense_lobe:
                        mode = "model-assisted low-overlap CT reconciliation"
                    description = f"Propagate kidney using {mode}"
                    reviewed = _source_slice_labels(_source_slice_runs(np.flatnonzero(included & optional)))
                    if reviewed:
                        description += f" · Confirmed terminal source slices {reviewed}"
                if renal:
                    indices = _renal_candidate_indices(chosen, selected, {} if local_selected else overlays)
                    replacement = seed_label
                else:
                    indices = (chosen != layer.mask) & selected[:, None, None]
                    replacement = chosen
                # The normal editing command clears model confidence only where labels change.
                doc.edit_mask(
                    self.active_series_uid, indices, replacement, layer_id=layer.layer_id,
                    cursor=tuple(self.current_3d_pos), description=description,
                )
                self._stop_ai_for_manual_edit()
                self._sync_committed_edit()
        elif review.manual_slice is not None and context_matches():
            self.slider_slice.setValue(review.manual_slice)
            self._toggle_outline(True)

    def _format_terminal_review(self, review, affine, seed_index, local_slices):
        direction = review["direction"]
        upper = direction * affine[2, 2] > 0
        first, last = review["first_z0"] + 1, review["last_z0"] + 1
        if review["reason"] == "ct_texture_optional":
            source_slices = str(first) if first == last else f"{first}–{last}"
            note = (
                f"Review possible upper-end tissue on source slices {source_slices}. "
                "Include each optional slice only after checking the original CT."
                if self.is_english else
                f"上端来源层 {source_slices} 有待核补画。请对照原片，逐层勾选后才计入。"
            )
            return upper, review["focus_z0"], note
        stop = review["last_accepted_z0"] + 1
        conflict = review["reason"] == "local_model_divergence"
        local_stop = ""
        if local_slices is not None:
            relative = (np.flatnonzero(local_slices) - seed_index) * direction
            end = seed_index + direction * max(relative.max(initial=0), 0) + 1
            local_stop = (f" Local tracking ends at slice {end}."
                          if self.is_english else f"局部跟踪至第 {end} 层。")
        if self.is_english:
            end = "Upper end" if upper else "Lower end"
            reason = ("Local and model-assisted outlines differ." if conflict else
                      "The candidate stops after a substantial cross-section.")
            note = f"{end}. {reason} Candidate ends at slice {stop}.{local_stop} Check source slices {first}–{last}."
        else:
            end = "上端" if upper else "下端"
            reason = "局部与模型辅助轮廓分歧" if conflict else "候选在截面仍较大时停止"
            note = f"{end}{reason}。候选至第 {stop} 层。{local_stop}请核对来源层 {first}–{last}。"
        return upper, review["focus_z0"], note

    def _propagation_note(self, mask, z, included, source, layer, renal, method_note):
        proposed = np.flatnonzero(included)
        ranges = _source_slice_labels(_source_slice_runs(proposed)) or "—"
        name = layer.display_name or self.cb_layers.currentText()
        msg = (
            f"{name} · Start at source slice {z + 1}. New slices ({len(proposed)}): {ranges}. "
            "Orange shows new segmentation; teal shows existing annotations."
            if self.is_english else
            f"{name} · 起始来源层 {z + 1}。新增 {len(proposed)} 层（{ranges}）。"
            "橙色表示新增分割，青色表示保留的已有标注。"
        )
        if not renal:
            return msg
        msg += (
            " Start from a clear slice near the middle of the kidney. Check that the first and last "
            "included slices cover both ends and review where nearby tissue touches the contour. "
            "Draw any missing slices by hand." if self.is_english else
            "建议在肾脏中段边界清晰的来源层起笔。采纳前请核对首末层是否覆盖两端，"
            "并检查轮廓与邻近组织相连的位置。若有漏层，请手动补画。"
        ) + method_note
        contact = _renal_search_window_contact_runs(mask, z, proposed, source.affine)
        if contact:
            contact_ranges = _source_slice_labels(contact)
            msg += (
                f"\nSearch-window contact on source slices {contact_ranges}. Tracking may stop early. "
                "Check the last candidate and adjacent slices, or redraw on a more complete middle slice."
                if self.is_english else
                f"\n来源层 {contact_ranges} 持续贴近局部搜索窗边缘，跟踪可能提前停止。"
                "请查看末层候选及邻层，或在更居中、轮廓完整的一层重画。"
            )
        return msg

    def _show_fat(self):
        doc, record, layer = self._object_context()
        source = record.source
        revision = doc.revision

        def valid():
            return record.source is source and self._context_matches(doc, record, layer, revision)

        e = self.is_english
        progress = QProgressDialog(
            "Measuring fat candidates…" if e else "正在逐层测量脂肪候选…",
            "Cancel" if e else "取消", 0, len(source.volume), self,
        )
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(300)
        progress.setAutoReset(False)

        def advance(z):
            progress.setValue(z)
            if (progress.wasCanceled() or self._active_source is not source
                    or self.study_document is not doc or doc.revision != revision):
                raise InterruptedError()

        try:
            soft_tissue = self.fat_soft_tissue.isChecked()
            mask = fat_mask(source, progress=advance, soft_tissue_only=soft_tissue)
        except InterruptedError:
            return
        except ValueError as exc:
            QMessageBox.warning(self, self.btn_fat.text(), str(exc))
            return
        finally:
            progress.close()
            progress.deleteLater()
        if not valid():
            return
        details = {
            "method": (
                "CT body contour HU threshold with partial-volume suppression at air–soft tissue interfaces"
                " including compact internal gas rims, coherent skin ramps and some detached supports, excluding identifiable marrow (research candidate)"
                if soft_tissue else
                "CT body contour HU threshold with air–soft tissue partial-volume suppression, research candidate"
            ),
            "method_version": "mui-ct-fat-body-threshold-v12" if soft_tissue else "mui-ct-fat-body-threshold-v7",
            "measurement_scope": "soft_tissue_excluding_supported_marrow" if soft_tissue else "all_fat_candidates",
            "lower_hu": -190, "upper_hu": -30, "compartment": "unclassified",
            "review_edits": [],
        }
        save = partial(self._write_bundle, source, mask, "fat", details, valid)
        msg = (
            "Body contour · −190 to −30 HU · typical air-boundary transitions excluded. Review thin fat on each slice. VAT/SAT not distinguished."
            if self.is_english
            else "体表轮廓内 −190 至 −30 HU 的脂肪候选，已筛除典型空气界面过渡。请逐层核对薄脂肪，未区分皮下与内脏脂肪。"
        )
        if soft_tissue:
            msg += (
                "\nSoft-tissue scope. Identifiable marrow is excluded where a narrow closed bone cavity "
                "has internal mineral evidence. A closed high-density bone wall and several independent dense internal foci may also support exclusion. "
                "Some partial-volume rims near small internal gas pockets and along continuous "
                "air-to-soft-tissue transitions at the skin are also excluded. The method can also exclude detached porous supports when two rails and a visible air gap are present. Review thin fat and restore candidates as needed. "
                "Manual restoration is recorded on export."
                if self.is_english else
                "\n软组织口径。排除有内部矿化证据的闭合窄骨腔内候选，亦复核闭合高密骨壁与多个独立高密灶。也会筛除部分封闭小含气腔、长段体表空气过渡，以及有双侧支架和真实空气间隔证据的部分离体含气物件。"
                "请核对薄脂肪。框选恢复会记录在导出清单。"
            )
        else:
            msg += ("\nAll fat candidates. Identifiable marrow remains in scope."
                    if self.is_english else "\n全脂肪候选口径，骨髓内符合条件的候选也计入。")
        self._preview_volume(
            source, mask, self.current_3d_pos[0], self.btn_fat.text(), msg, save=save, fat_details=details
        )

    def _preview_volume(self, source, mask, z, title, note, *, accept=False, save=None,
                        existing_slices=None, included=None, fat_details=None, review_ends=False,
                        alternate=None, terminal_review=None, optional_slices=None,
                        optional_overlays=None):
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        lay = QVBoxLayout(dialog)
        intro = QLabel(note)
        intro.setTextFormat(Qt.PlainText)
        intro.setWordWrap(True)
        lay.addWidget(intro)
        image = FatReviewImage(mask.shape[1:]) if fat_details is not None else QLabel()
        image.setAlignment(Qt.AlignCenter)
        lay.addWidget(image)
        stats = QLabel()
        lay.addWidget(stats)
        slider = QSlider(Qt.Horizontal)
        slider.setRange(0, len(mask) - 1)
        slider.setValue(z)
        lay.addWidget(slider)
        buttons = QDialogButtonBox(
            (QDialogButtonBox.Ok | QDialogButtonBox.Cancel) if accept else QDialogButtonBox.Close
        )
        rows = slice_statistics(source, mask)
        optional_overlays = optional_overlays or {}
        for row in slice_statistics(source, optional_overlays, indices=optional_overlays):
            rows[row[0] - 1] = row
        has_optional = bool(
            (optional_slices is not None and optional_slices.any())
            or (alternate is not None and alternate.optional_slices is not None and alternate.optional_slices.any())
        )
        if alternate is not None:
            choice = QComboBox()
            choice.setObjectName("renalCandidateChoice")
            choice.setAccessibleName("Candidate to apply" if self.is_english else "采纳候选")
            choice.addItems(["Model-assisted", "Local tracking"] if self.is_english else ["模型辅助", "局部跟踪"])
            lay.addWidget(choice)
            show_difference = QCheckBox(
                "Show the other candidate's exclusive regions in purple"
                if self.is_english else "用紫色显示另一候选独有的区域"
            )
            show_difference.setObjectName("renalLocalComparison")
            lay.addWidget(show_difference)
            show_difference.toggled.connect(lambda: render(slider.value()))
        can_outline = terminal_review is not None and (review_ends or bool(terminal_review.entries))
        if has_optional or can_outline:
            review_buttons = QHBoxLayout()
            optional_note = None
            if has_optional:
                optional_note = QLabel()
                optional_note.setWordWrap(True)
                optional_note.setObjectName("renalOptionalSlices")
                lay.addWidget(optional_note)
                jump_optional = QPushButton("Find optional slice" if self.is_english else "定位待核末层")
                jump_optional.setObjectName("renalOptionalJump")

                def jump_to_optional():
                    pending = np.flatnonzero(selection.optional)
                    if pending.size:
                        following = pending[pending > slider.value()]
                        slider.setValue(int(following[0] if following.size else pending[0]))

                jump_optional.clicked.connect(jump_to_optional)
                review_buttons.addWidget(jump_optional)
            for upper, focus, note in (terminal_review.entries if terminal_review is not None else ()):
                review_note = QLabel(note)
                review_note.setTextFormat(Qt.PlainText)
                review_note.setWordWrap(True)
                review_note.setObjectName("renalUpperDisagreement" if upper else "renalLowerDisagreement")
                lay.addWidget(review_note)
                label = ("Review upper end" if upper else "Review lower end") if self.is_english else (
                    "核对上端" if upper else "核对下端"
                )
                jump_to_review = QPushButton(label)
                jump_to_review.setObjectName("renalUpperDisagreementJump" if upper else "renalLowerDisagreementJump")
                jump_to_review.clicked.connect(lambda _, k=focus: slider.setValue(k))
                review_buttons.addWidget(jump_to_review)
            if can_outline:
                outline_here = QPushButton(
                    "Leave preview and outline here" if self.is_english else "退出预览并在此层圈画"
                )
                outline_here.setObjectName("renalOutlineReviewSlice")

                def outline_after_preview():
                    terminal_review.manual_slice = slider.value()
                    dialog.reject()

                outline_here.clicked.connect(outline_after_preview)
                review_buttons.addWidget(outline_here)
            lay.addLayout(review_buttons)
        if included is not None:
            selection = _PropagationSlices(included, optional_slices)
            selection.update(included)
            if alternate is not None:
                choices = [selection, _PropagationSlices(alternate.available, alternate.optional_slices)]
                masks = [mask, alternate.mask]
                notes = [note, alternate.note]
                table_cache = {0: rows}

                def select_candidate(index):
                    nonlocal mask, rows, selection
                    alternate.selected = bool(index)
                    mask, selection = masks[index], choices[index]
                    if index not in table_cache:
                        table_cache[index] = slice_statistics(source, mask)
                    rows = table_cache[index]
                    intro.setText(notes[index])
                    selection.update(included)
                    render(slider.value())

                choice.currentIndexChanged.connect(select_candidate)
            keep = QCheckBox("Apply this proposed slice" if self.is_english else "采纳本候选层")
            keep.setObjectName("propagationKeepSlice")
            lay.addWidget(keep)
            bounds = QHBoxLayout()
            for label, mode in (
                ("Start here" if self.is_english else "从此层开始", "start"),
                ("End here" if self.is_english else "到此层结束", "end"),
                (("Reset slice selection" if self.is_english else "恢复默认选层") if has_optional else
                 ("Include all" if self.is_english else "恢复全部候选层"), "reset"),
            ):
                button = QPushButton(label)
                if mode == "reset":
                    button.setObjectName("propagationResetSlices")
                button.clicked.connect(lambda _, m=mode: set_bound(m))
                bounds.addWidget(button)
            lay.addLayout(bounds)

            def set_bound(mode):
                if mode == "start":
                    selection.first, selection.last = slider.value(), max(slider.value(), selection.last)
                elif mode == "end":
                    selection.first, selection.last = min(selection.first, slider.value()), slider.value()
                else:
                    selection.first, selection.last = 0, len(mask) - 1
                    selection.checked[:] = selection.defaults
                selection.update(included)
                render(slider.value())

            def set_included(on):
                selection.checked[slider.value()] = included[slider.value()] = on
                render(slider.value())

            keep.clicked.connect(set_included)

            if review_ends:
                jumps = QHBoxLayout()

                def jump_to_end(end):
                    remaining = np.flatnonzero(included)
                    if remaining.size:
                        slider.setValue(int(remaining[-1 if end else 0]))

                for end, en, zh in ((False, "First included slice", "查看首个采纳层"),
                                    (True, "Last included slice", "查看最后采纳层")):
                    jump = QPushButton(en if self.is_english else zh)
                    jump.setObjectName("renalReviewLast" if end else "renalReviewFirst")
                    jump.clicked.connect(lambda _, last=end: jump_to_end(last))
                    jumps.addWidget(jump)
                lay.addLayout(jumps)

        if fat_details is not None:
            adjust = QHBoxLayout()
            mode = QComboBox()
            mode.addItems(["Review", "Drag to exclude", "Drag to restore HU candidates"] if self.is_english else
                          ["逐层查看", "框选剔除", "框选恢复阈值内候选"])
            undo = QPushButton("Undo correction" if self.is_english else "撤销校正")
            undo.setEnabled(False)
            adjust.addWidget(mode)
            adjust.addWidget(undo)
            lay.addLayout(adjust)
            history = []

            def edit_mode(selected):
                image.editing = bool(selected)
                image.setCursor(Qt.CrossCursor if selected else Qt.ArrowCursor)

            def edit_region(y0, y1, x0, x1):
                index = slider.value()
                area = np.s_[y0:y1, x0:x1]
                before = mask[index][area].copy()
                if mode.currentIndex() == 1:
                    mask[index][area] = 0
                    action = "exclude"
                elif mode.currentIndex() == 2:
                    plane = source.volume[index]
                    valid = _valid_hu_samples(plane, source.datasets[index])
                    mask[index][area] = (valid[area] & (plane[area] >= fat_details["lower_hu"])
                                         & (plane[area] <= fat_details["upper_hu"]))
                    action = "restore_hu"
                else:
                    return
                if np.array_equal(mask[index][area], before):
                    return
                fat_details["review_edits"].append({"slice_1_based": index + 1, "action": action,
                                                     "rectangle_yx_half_open": [y0, y1, x0, x1]})
                history.append((index, area, before))
                del history[:-20]
                undo.setEnabled(True)
                rows[index] = slice_statistics(source, mask, indices=[index])[0]
                render(index)

            def undo_region():
                index, area, before = history.pop()
                mask[index][area] = before
                fat_details["review_edits"].pop()
                rows[index] = slice_statistics(source, mask, indices=[index])[0]
                undo.setEnabled(bool(history))
                slider.setValue(index)
                render(index)

            mode.currentIndexChanged.connect(edit_mode)
            image.region_selected.connect(edit_region)
            undo.clicked.connect(undo_region)

        def render(index):
            if fat_details is not None:
                image.start = None
                image.band.hide()
            plane = source.volume[index]
            low, high = (
                (-200.0, 220.0) if source.geometry.hu_calibrated else np.percentile(plane, (1, 99))
            )
            gray = np.clip((plane - low) * (255 / max(high - low, 1e-5)), 0, 255).astype(np.uint8)
            rgb = np.repeat(gray[:, :, None], 3, axis=2)
            model_selected = alternate is None or not alternate.selected
            shown = optional_overlays.get(index, mask[index]) if model_selected else mask[index]
            fg = shown != 0
            color = (50, 220, 200) if existing_slices is not None and existing_slices[index] else (255, 160, 35)
            if included is not None:
                buttons.button(QDialogButtonBox.Ok).setEnabled(bool(included.any()))
                keep.setEnabled(bool(selection.available[index] and selection.first <= index <= selection.last))
                keep.setChecked(bool(included[index]))
                if has_optional:
                    pending = np.flatnonzero(selection.optional)
                    jump_optional.setEnabled(bool(pending.size))
                    optional_note.setVisible(bool(pending.size))
                    ranges = _source_slice_labels(_source_slice_runs(pending))
                    optional_note.setText(
                        f"Optional source slices {ranges}. Review the yellow outlines and select each slice to include."
                        if self.is_english else
                        f"来源层 {ranges} 是待核末层，默认不采纳。请核对黄色轮廓，逐层勾选需要保留的候选。"
                    )
                    keep.setText(
                        ("Include this optional slice" if self.is_english else "采纳本待核末层")
                        if selection.optional[index] else
                        ("Apply this proposed slice" if self.is_english else "采纳本候选层")
                    )
                if selection.available[index] and not included[index]:
                    if selection.optional[index]:
                        color = (245, 220, 60)
                    else:
                        fg = np.zeros_like(fg)
            if alternate is not None and show_difference.isChecked():
                other_plane = (masks[1][index] if model_selected else
                               optional_overlays.get(index, masks[0][index]))
                other_only = (other_plane != 0) & (shown == 0)
                rgb[other_only] = rgb[other_only] * 0.5 + np.array([184, 115, 255]) * 0.5
            rgb[fg] = rgb[fg] * 0.5 + np.asarray(color) * 0.5
            h, w = plane.shape
            frame = QImage(rgb.data, w, h, w * 3, QImage.Format_RGB888)
            axes = source.affine[:3, :3]
            ratio = (w * np.linalg.norm(axes[:, 0])) / (h * np.linalg.norm(axes[:, 1]))
            image.setPixmap(
                QPixmap.fromImage(frame).scaled(
                    max(1, round(400 * min(1, ratio))),
                    max(1, round(400 * min(1, 1 / ratio))),
                    Qt.IgnoreAspectRatio,
                    Qt.SmoothTransformation,
                )
            )
            total = sum(r[3] for i, r in enumerate(rows)
                        if included is None or existing_slices[i] or included[i])
            excluded = included is not None and selection.available[index] and not included[index]
            row = (index + 1, 0, 0., 0., None, 0) if excluded else rows[index]
            mean = "—" if row[4] is None else f"{row[4]:.1f}"
            stats.setText(
                f"Slice {index + 1}/{len(mask)} · {row[1]} voxels · {row[2]:.1f} mm² · mean HU {mean}\nTotal {total:.2f} mL"
                if self.is_english
                else f"第 {index + 1}/{len(mask)} 层 · {row[1]} 体素 · {row[2]:.1f} mm² · 平均 HU {mean}\n总体积 {total:.2f} mL"
            )

        slider.valueChanged.connect(render)
        render(z)
        if save is not None:
            button = QPushButton(
                "Export table and slices…" if self.is_english else "导出表格与逐层分割…"
            )
            button.clicked.connect(lambda: save())
            lay.addWidget(button)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        lay.addWidget(buttons)
        return dialog.exec() == QDialog.Accepted
