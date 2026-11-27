"""Rotatable mesh preview with original-resolution shape and export inputs."""

import numpy as np
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

import mesh3d


class MeshView(QLabel):
    """可用鼠标拖动旋转的三维预览控件。

    横向拖动改方位角、纵向拖动改俯仰角，灵敏度 0.5°/px（实测这个值在 360px 视图上
    拖过半屏正好转半圈，手感接近常见的三维查看器）。俯仰角夹在 ±89°：到 ±90° 时
    视线与旋转轴共线，方位角失去意义（万向节锁），画面会在拖动中突然翻转。

    自身只负责「把像素位移换算成角度并发信号」，不碰网格与渲染——渲染策略
    （拖动降质、松手提质）由弹窗持有，因为只有它知道两套网格。
    """
    rotated = Signal(float, float)   # (azimuth, elevation)，已累积的绝对角度
    settled = Signal()               # 松开鼠标：可以做高质量重渲染了

    def __init__(self, azimuth=30.0, elevation=20.0, parent=None):
        super().__init__(parent)
        self.azimuth, self.elevation = float(azimuth), float(elevation)
        self._last = None
        self.setCursor(Qt.OpenHandCursor)

    def mousePressEvent(self, ev):
        self._last = ev.position(); self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, ev):
        if self._last is None: return
        p = ev.position(); dx = p.x() - self._last.x(); dy = p.y() - self._last.y()
        self._last = p
        self.azimuth = (self.azimuth + dx * 0.5) % 360.0
        self.elevation = max(-89.0, min(89.0, self.elevation - dy * 0.5))
        self.rotated.emit(self.azimuth, self.elevation)

    def mouseReleaseEvent(self, ev):
        if self._last is None: return
        self._last = None; self.setCursor(Qt.OpenHandCursor); self.settled.emit()

    def set_angles(self, azimuth, elevation):
        """由预设视角按钮调用：直接跳到指定角度（同样走 rotated → settled 两步）。"""
        self.azimuth = float(azimuth) % 360.0
        self.elevation = max(-89.0, min(89.0, float(elevation)))
        self.rotated.emit(self.azimuth, self.elevation); self.settled.emit()


class MeshPreviewDialog(QDialog):
    """Keep the measurement/export surface separate from interactive rendering."""

    def __init__(self, vertices, faces, stats, *, name, rgb, english, export_callback, style,
                 parent=None):
        super().__init__(parent)
        self.vertices = vertices
        self.faces = faces
        self.stats = stats
        self.name = name
        self.rgb = rgb
        self.english = english
        self.export_callback = export_callback
        components = mesh3d.surface_components(len(vertices), faces)
        self.drag_vertices, self.drag_faces = mesh3d.decimate_vertex_clustering(
            vertices, faces, grid=16, components=components)
        self.preview_vertices, self.preview_faces = (
            mesh3d.decimate_vertex_clustering(vertices, faces, grid=32, components=components)
            if len(faces) > 10000 else (vertices, faces))
        self._render_busy = False
        self.setWindowTitle(f"3D · {name}")
        self.setStyleSheet(style)
        layout = QVBoxLayout(self)
        self.view = MeshView(azimuth=30.0, elevation=20.0)
        self.view.setFixedSize(360, 360)
        self.view.setStyleSheet("background:#0D1117; border:1px solid #30363D;")
        self.angle_label = QLabel()
        self.angle_label.setStyleSheet("color:#9BAABD; font-size:10px;")
        self.view.rotated.connect(self._render_drag)
        self.view.settled.connect(self._render_full)
        row = QHBoxLayout(); row.addWidget(self.view); row.addStretch()
        col = QVBoxLayout()
        col.addWidget(QLabel("View" if english else "视角"))
        for label_zh, label_en, az, el in (("前", "Ant", 90, 0), ("后", "Post", 270, 0),
                                           ("左", "Left", 180, 0), ("右", "Right", 0, 0),
                                           ("上", "Sup", 90, 89), ("斜", "Oblique", 30, 20)):
            button = QPushButton(label_en if english else label_zh)
            button.setFixedWidth(74)
            button.clicked.connect(lambda _=False, a=az, e=el: self.view.set_angles(a, e))
            col.addWidget(button)
        col.addStretch(); row.addLayout(col); layout.addLayout(row)
        layout.addWidget(self.angle_label)
        self._render_full()
        available = stats.get('volume_available', stats['volume_mm3'] is not None)
        if available:
            text = (f"Surface {stats['surface_area_mm2'] / 100:.1f} cm² · "
                    f"Volume {stats['volume_mm3'] / 1000:.1f} mL · "
                    f"Sphericity {stats['sphericity']:.3f} · {stats['n_faces']:,} faces"
                    if english else
                    f"表面积 {stats['surface_area_mm2'] / 100:.1f} cm² · "
                    f"体积 {stats['volume_mm3'] / 1000:.1f} mL · "
                    f"球形度 {stats['sphericity']:.3f} · {stats['n_faces']:,} 面片")
        else:
            text = (f"Visible surface {stats['surface_area_mm2'] / 100:.1f} cm² · "
                    f"Volume unavailable · Sphericity unavailable · {stats['n_faces']:,} faces"
                    if english else
                    f"可见表面积 {stats['surface_area_mm2'] / 100:.1f} cm² · "
                    f"体积不可用 · 球形度不可用 · {stats['n_faces']:,} 面片")
        layout.addWidget(QLabel(text))
        if not available:
            reason = ('The mask reaches the image boundary.' if english else '蒙版触及影像边界。') if stats.get(
                'mask_touches_boundary') else ('The surface does not enclose a consistently oriented volume.'
                                               if english else '表面未形成朝向一致的闭合体积。')
            note = QLabel(reason + (' Surface preview and STL export remain available.' if english else
                                    '可继续预览表面或导出 STL。'))
        else:
            note = QLabel("Measurements and STL use the full surface. The preview may be simplified."
                          if english else "测量与 STL 导出使用完整表面，预览可使用减面网格。")
        note.setWordWrap(True)
        note.setStyleSheet("color:#9BAABD; font-size:10px;")
        layout.addWidget(note)
        button = QPushButton("Export STL" if english else "导出 STL")
        button.clicked.connect(self._export)
        layout.addWidget(button)

    def _paint(self, vertices, faces):
        arr = np.ascontiguousarray(mesh3d.render_mesh(
            vertices, faces, size=360, azimuth=self.view.azimuth,
            elevation=self.view.elevation, rgb=self.rgb))
        h, w = arr.shape[:2]
        self.view.setPixmap(QPixmap.fromImage(
            QImage(arr.data, w, h, w * 4, QImage.Format_RGBA8888).copy()))
        self.angle_label.setText(
            ("Azimuth %.0f° · Elevation %.0f° — drag to rotate" if self.english else
              "方位角 %.0f° · 俯仰角 %.0f° —— 按住拖动可旋转")
             % (self.view.azimuth, self.view.elevation))

    def _render_drag(self, _azimuth, _elevation):
        if self._render_busy:
            return
        self._render_busy = True
        try:
            self._paint(self.drag_vertices, self.drag_faces)
        finally:
            self._render_busy = False

    def _render_full(self):
        self._paint(self.preview_vertices, self.preview_faces)

    def _export(self):
        self.export_callback(self.name, self.vertices, self.faces)
