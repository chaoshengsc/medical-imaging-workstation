"""Named object editing, propagation preview and source-bound fat measurements."""

from functools import partial

import numpy as np
from PySide6.QtCore import QRect, Qt, Signal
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
from annotation_state import restore_object_command
from constants import MANUAL_TRACK_LABEL
from workstation_ui.object_masks import (
    _valid_hu_samples,
    export_object,
    fat_mask,
    propagate_seed,
    slice_statistics,
)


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
        self.btn_export_object = QPushButton()
        self.btn_export_object.clicked.connect(self._export_selected_object)
        edit.addWidget(self.btn_export_object)
        self.btn_import_object = QPushButton()
        self.btn_import_object.clicked.connect(self._import_object_bundle)
        edit.addWidget(self.btn_import_object)
        self.btn_fat = QPushButton()
        self.btn_fat.clicked.connect(self._show_fat)
        results.addWidget(self.btn_fat)

    def _refresh_object_controls(self, record, layer, connected):
        e = self.is_english
        enabled = bool(connected and record.source.affine is not None)
        editable = enabled and layer is not None and not layer.readonly and layer.kind == "lesion"
        for button, condition, en, zh in (
            (self.btn_style_object, editable, "Object name and color", "对象名称与颜色"),
            (self.btn_outline_object, editable, "Outline object", "圈画对象"),
            (self.btn_pick_object, enabled, "Pick object (S)", "点选对象 (S)"),
            (self.btn_import_object, enabled and layer is not None and not layer.readonly,
             "Resume object from folder…", "从对象文件夹继续标注…"),
            (self.btn_propagate, editable, "Extend from an annotated slice…", "从已有层扩展分割…"),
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

    def _propagate_object(self):
        doc, record, layer = self._object_context()
        if layer.readonly or layer.kind != "lesion":
            return
        revision = doc.revision
        title = self.btn_propagate.text()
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
            if not ok or not self._context_matches(doc, record, layer, revision):
                return
            z = int(choice) - 1
        try:
            result = propagate_seed(record.source.volume, layer.mask, z, affine=record.source.affine)
        except ValueError as exc:
            QMessageBox.information(self, title, str(exc))
            return
        changed = (result != layer.mask)
        proposed = np.flatnonzero(np.any(changed, axis=(1, 2)))
        if not len(proposed):
            QMessageBox.information(
                self, title, "未找到可信的相邻层延伸 / No supported extension"
            )
            return
        groups = np.split(proposed + 1, np.flatnonzero(np.diff(proposed) != 1) + 1)
        ranges = ", ".join(str(g[0]) if len(g) == 1 else f"{g[0]}–{g[-1]}" for g in groups)
        name = layer.display_name or self.cb_layers.currentText()
        msg = (
            f"{name} · Start at source slice {z + 1}. New slices ({len(proposed)}): {ranges}. "
            "Orange shows new segmentation; teal shows existing annotations."
            if self.is_english else
            f"{name} · 起始来源层 {z + 1}。新增 {len(proposed)} 层（{ranges}）。"
            "橙色表示新增分割，青色表示保留的已有标注。"
        )
        included = np.any(changed, axis=(1, 2))
        if self._preview_volume(record.source, result, z, title, msg, accept=True,
                                existing_slices=occupied, included=included):
            changed &= included[:, None, None]
            if included.any() and self._context_matches(doc, record, layer, revision):
                # The normal editing command clears model confidence only where labels change.
                doc.edit_mask(
                    self.active_series_uid, changed, result, layer_id=layer.layer_id,
                    cursor=tuple(self.current_3d_pos), description="Propagate object",
                )
                self._stop_ai_for_manual_edit()
                self._sync_committed_edit()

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
            if progress.wasCanceled():
                raise InterruptedError()

        try:
            mask = fat_mask(source, progress=advance)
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
            "method": "CT body contour HU threshold, research candidate",
            "method_version": "mui-ct-fat-body-threshold-v2",
            "lower_hu": -190, "upper_hu": -30, "compartment": "unclassified",
            "review_edits": [],
        }
        save = partial(self._write_bundle, source, mask, "fat", details, valid)
        msg = (
            "Body contour · −190 to −30 HU · research candidates; review each slice. VAT/SAT not distinguished."
            if self.is_english
            else "体表轮廓内 −190 至 −30 HU 的脂肪候选。请逐层核对，未区分皮下与内脏脂肪。"
        )
        self._preview_volume(
            source, mask, self.current_3d_pos[0], self.btn_fat.text(), msg, save=save, fat_details=details
        )

    def _preview_volume(self, source, mask, z, title, note, *, accept=False, save=None, existing_slices=None, included=None, fat_details=None):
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
        if included is not None:
            candidates = included.copy()
            individual = candidates.copy()
            first, last = 0, len(mask) - 1
            keep = QCheckBox("Apply this proposed slice" if self.is_english else "采纳本候选层")
            lay.addWidget(keep)
            bounds = QHBoxLayout()
            for label, mode in (
                ("Start here" if self.is_english else "从此层开始", "start"),
                ("End here" if self.is_english else "到此层结束", "end"),
                ("Include all" if self.is_english else "恢复全部候选层", "reset"),
            ):
                button = QPushButton(label)
                button.clicked.connect(lambda _, m=mode: set_bound(m))
                bounds.addWidget(button)
            lay.addLayout(bounds)

            def set_bound(mode):
                nonlocal first, last
                if mode == "start":
                    first, last = slider.value(), max(slider.value(), last)
                elif mode == "end":
                    first, last = min(first, slider.value()), slider.value()
                else:
                    first, last = 0, len(mask) - 1
                    individual[:] = candidates
                included[:] = False
                included[first:last + 1] = individual[first:last + 1]
                render(slider.value())

            def set_included(on):
                individual[slider.value()] = included[slider.value()] = on
                render(slider.value())

            keep.clicked.connect(set_included)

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
            fg = mask[index] != 0
            color = (50, 220, 200) if existing_slices is not None and existing_slices[index] else (255, 160, 35)
            if included is not None:
                buttons.button(QDialogButtonBox.Ok).setEnabled(bool(included.any()))
                keep.setEnabled(bool(candidates[index] and first <= index <= last))
                keep.setChecked(bool(included[index]))
                if candidates[index] and not included[index]:
                    fg = np.zeros_like(fg)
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
            excluded = included is not None and candidates[index] and not included[index]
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
