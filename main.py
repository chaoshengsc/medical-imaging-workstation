# =============================================================================
# 医学影像工作站 Pro + 重建实验室
# Medical Imaging Workstation Pro + Recon Lab
#
# 技术栈：PySide6 (Qt6 Python绑定) + NumPy + pydicom + scikit-image
# 架构：多文件模块化
#   ai_engine.py    — AutoAIEngineThread（后台 AI 推理线程）
#   graphics_view.py — MedicalGraphicsView（影像交互视图组件）
#   recon.py        — 纯计算重建算法（无 Qt 依赖）
#   main.py         — MedicalViewer 主窗口 + 入口
# =============================================================================

import json
import math
import os
import re
import secrets
import sys

import numpy as np
import pydicom as pydicom  # 保留旧脚本的 public module alias
from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QImage, QKeySequence, QPixmap
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMainWindow, QMessageBox

# 子模块导入
import app_paths
import mpr_geometry
import projection
from ai_engine import TARGET_SPACING, AutoAIEngineThread
from annotation_lab import AnnotationMixin
from compare_lab import CompareMixin
from constants import (
    AXIAL,
    CORONAL,
    LABEL_LUT,
    LABELS_JSON,
    LUNG_FALLBACK_LABEL,
    MANUAL_TRACK_LABEL,
    MODEL_PATH,
    RECON_DL_VIEWS,
    SAGITTAL,
    TOOL_CROP,
    TOOL_DRAW,
    TOOL_POINTER,
    TOOL_RECT_CROP,
    TOOL_ROI,
    TOOL_RULER,
    TOOL_SEG_BRUSH,
    TOOL_SEG_ERASE,
)
from dicom_geometry import (
    SeriesGeometry,
    ct_preview_rescale,
)
from edition import resolve_edition
from interaction import InteractionMixin
from recon_lab import ReconLabMixin
from study_data import (
    SeriesVolume,
    StudyDocument,
    is_supported_classic_image,
    read_series_directory,
)
from study_data import _int_tag as _int_tag
from ui_builder import UiBuilderMixin
from windowing import raw_display_window


def is_supported_classic_ct(ds) -> bool:
    """CT 模型入口仍只接受 Classic CT；通用读取另支持 Classic MR。"""
    return str(getattr(ds, 'Modality', '')).upper() == 'CT' and is_supported_classic_image(ds)


# AutoAIEngineThread → 已移至 ai_engine.py
# =========================================================================
# 主窗口：医学影像工作站
# 负责：DICOM 加载、多平面临床阅片渲染、窗位/工具/布局/AI 调度、i18n 重译、键盘导航。
#       UI 构建见 UiBuilderMixin（ui_builder.py），重建实验室见 ReconLabMixin
#       （recon_lab.py），双序列对比见 CompareMixin（compare_lab.py），标注/分割/
#       器官定量见 AnnotationMixin（annotation_lab.py），Cine/MPR 交互见
#       InteractionMixin（interaction.py）。keyPressEvent 因 Qt 重写需留本体（MRO）。
# =========================================================================
class MedicalViewer(QMainWindow, ReconLabMixin, CompareMixin, AnnotationMixin,
                    UiBuilderMixin, InteractionMixin):
    # 临床标准窗宽/窗位预设值（中英文键名均支持，兼容语言切换后的下拉选项）
    # 提为类级常量避免在每次 update_display 中重新构造（MPR 多窗模式下每帧 4 次浪费）
    _WW_PRESETS = {"Lung": 1500, "Medi": 400, "Bone": 1500, "Vasc": 600, "Abdo": 150, "Brain": 80,
                   "肺窗": 1500, "纵隔": 400, "骨窗": 1500, "血管": 600, "腹部": 150, "脑窗": 80}
    _WL_PRESETS = {"Lung": -500, "Medi": 40, "Bone": 400, "Vasc": 150, "Abdo": 30, "Brain": 40,
                   "肺窗": -500, "纵隔": 40, "骨窗": 400, "血管": 150, "腹部": 30, "脑窗": 40}

    def __init__(self, data_dir=None, *, project_dir=None, autosave=True, restore_recent=False, edition=None):
        super().__init__()
        self.edition = resolve_edition(edition)
        self.setWindowTitle(self.edition.title_en)
        self.resize(1600, 950)

        # --- 影像数据 ---
        self.dicom_datasets = []          # 按 Z 轴位置排序的 pydicom Dataset 列表
        self.study_document = None
        self.active_series_uid = None
        self._active_source = None
        self.current_slice_idx = 0        # 当前显示的切片索引（冗余字段，实际以 current_3d_pos[0] 为准）
        self.views = {}                   # {vid: {'container', 'view', 'cb_plane', ...}} 视图字典

        # --- 工具与标注 ---
        self.active_tool = TOOL_POINTER
        # global_annotations 结构：{'all': [全局标注列表], slice_idx: [该切片标注列表]}
        # 'all' 键下的标注会穿透所有切片显示（由 chk_global_scope 控制新标注归属）
        self.global_annotations = {'all': []}

        # --- 3D 体数据 ---
        self.volume_hu = None             # 完整 HU 值体素数组 shape=(Z, H, W)，float32
        self._default_window = (1500, -500)
        # 四项能力必须分别由 DICOM contract 证明；不能由“数组能堆叠”推断解剖/物理语义。
        self.hu_calibrated = False
        self._ct_preview_scale = None     # 显示专用变换，不改变 volume_hu / HU capability
        self.canonical_orientation = False
        self.inplane_spacing_valid = False
        self.uniform_z_geometry_valid = False
        self.series_geometry = SeriesGeometry(False, False, False, False, None, None, None)
        self.volume_mask = None           # AI 多器官标签图，shape=(Z,H,W) uint8：0=背景,1-24=器官,255=手动追踪
        self._ai_resampled = None         # 本次推理是否做过 spacing 重采样 (原shape, 送入shape)
        self.volume_conf = None           # 逐体素置信度 uint8（255=1.0）；仅 ONNX 路径产出，数学降级时为 None
        self.organ_names = self._load_organ_labels()  # {类别号: (中文名, 英文名)}，用于图例
        self._organ_stats = []            # 最近一次器官定量结果，供面板显示与 CSV 导出
        self._hidden_organs = set()       # 被用户在图例中点隐的器官类别，渲染时跳过
        self._mask_undo = []              # 分割编辑撤销栈：[(切片号, 编辑前蒙版切片)]，上限 20
        self._display_layer_id = None     # 原始 AI 对照不替换活动可编辑数组。
        # 只有用户确认清空已有非零 mask 后才为 True；普通全零 placeholder 不能落成 cache hit。
        self._mask_cache_clear_requested = False
        self.is_english = False           # 界面语言，False=中文，True=英文
        self.anonymize = False            # 脱敏模式：显示层隐去患者身份信息（不改底层 DICOM）
        self._anon_session_nonce = ''     # 每次成功 load 后随机生成；匿名导出同 load 内稳定
        default_output_dir = app_paths.default_exports_dir()
        # 内部工程缓存与用户显式 export 分开建模；测试可分别重定向到临时目录。
        self.persistence_dir = default_output_dir
        self.export_dir = default_output_dir
        self.current_3d_pos = [0, 0, 0]  # [z, y, x]，MPR 联动的三维光标位置

        # --- 双序列随访对比状态（轻量版：独立模式，不改单体数据模型）---
        self.compare_mode_active = False  # 是否处于对比模式，影响 update_display 分支
        self.compare_volume = None        # 对比（既往）序列的 HU 体数据，shape=(Z2,H,W)
        self.compare_datasets = []        # 对比序列的 pydicom Dataset 列表
        self._pre_compare_layout = 0      # 进入对比模式前的布局，退出时还原
        self._primary_zpos = None         # 主序列各层的解剖 z 坐标(mm)，用于对比配准
        self._compare_zpos = None         # 对比序列各层的解剖 z 坐标(mm)

        # --- Cine 电影播放 ---
        self.cine_timer = QTimer(self)    # 自动连续翻片定时器
        self.cine_timer.timeout.connect(self._cine_step)
        self._cine_dir = 1                # 往返(bounce)播放方向：+1 向下 / -1 向上

        # --- 重建实验室状态 ---
        self.recon_mode_active = False    # 是否处于重建实验室 Tab，影响 update_display() 的行为分支
        self._pre_recon_layout = 0        # 进入重建实验室前的布局模式，退出时用于还原
        self._recon_ref_z = None          # V1 参考图上次渲染的切片号；仅当它改变才重置重建流水线
        self.current_sinogram = None      # 当前切片的弦图（Radon 变换结果），shape=(detectors, angles)
        self.current_theta = None         # 弦图对应的角度数组，单位为度
        self._last_recon_img = None       # 最近一次矩阵重建结果（n×n，未放大），作为下次生成弦图的输入源
        self._phantom_img = None          # 内置 Shepp-Logan 模体；非 None 时重建链路以它为源，无需导入任何数据

        # --- AI 引擎状态 ---
        self.ai_thread = None             # AutoAIEngineThread 实例
        # _ai_generation：每次加载新数据自增，回调中比对该值可丢弃旧数据的结果（竞态保护）
        self._ai_generation = 0
        self._ai_state = 'standby'        # 'standby' | 'running' | 'done' | 'failed' | 'stopped'
        self._ai_time_ms = 0.0            # 最近一次 AI 推理耗时（毫秒）

        # --- 系统矩阵缓存 ---
        # DMR/ART 都需要构建 A 矩阵，计算代价极高（O(n²) 次 Radon 变换）
        # 当图像尺寸和角度配置不变时，直接复用缓存，避免重复等待
        self._cached_A = None             # 缓存的系统矩阵 A，shape=(n_rays, n*n)
        self._cached_A_key = None         # 缓存的 key=(n, len(theta), theta[0], theta[-1])

        # BP 结果缓存：FBP 需要先运行 BP，两者共享缓存避免重复计算
        self._cached_bp = None            # 缓存的 BP 重建结果
        self._cached_bp_sino = None       # 缓存对应的弦图对象引用（用 is 比较，避免 id() 回收复用风险）

        self._init_project_storage(project_dir, autosave)
        self.setup_stylesheet()
        self.init_ui()
        self.update_language()

        # 初始可见性立即确定；switch_layout 只把尺寸适配延迟到下个布局周期。
        # 旧的 50ms 回调会在用户已切模式 / 测试已安装其它数据后强制重置为单窗。
        self.switch_layout(0)
        self._sync_matrix_buttons()

        # 可选：启动时加载指定 DICOM 目录（由入口 --data 传入或测试显式指定）；
        # 普通启动入口（restore_recent=True 且未指定 --data）自动恢复最近一次成功保存的工程。
        if data_dir is not None:
            if os.path.isdir(data_dir):
                self.load_data(data_dir)
        elif restore_recent and self.edition.enable_clinical_tab:
            self.restore_recent_session()
        if not self.edition.enable_clinical_tab and self.edition.enable_recon_tab:
            self.tabs.setCurrentWidget(self.tab_recon)
            if self.volume_hu is None and self._phantom_img is None:
                self.toggle_phantom()

    def _load_organ_labels(self):
        """加载器官名表 organ_labels_candidate.json；缺失时回退到内置高置信名称。
        映射为实测所得=TotalSegmentator class_map_part_organs（见该 JSON 的 _meta 与 experiments/）。"""
        fallback = {5: ("肝", "Liver"),
                    10: ("左肺上叶", "Lung UL (L)"), 11: ("左肺下叶", "Lung LL (L)"),
                    12: ("右肺上叶", "Lung UL (R)"), 13: ("右肺中叶", "Lung ML (R)"),
                    14: ("右肺下叶", "Lung LL (R)"),
                    MANUAL_TRACK_LABEL: ("手动追踪", "Manual"),
                    LUNG_FALLBACK_LABEL: ("肺（降级算法）", "Lungs (fallback)")}
        try:
            with open(LABELS_JSON, encoding='utf-8') as f:
                data = json.load(f)
            names = {int(k): (v.get("name_zh", f"类{k}"), v.get("name_en", f"cls{k}"))
                     for k, v in data.get("labels", {}).items()}
            names[MANUAL_TRACK_LABEL] = ("手动追踪", "Manual")
            # 与 MANUAL_TRACK_LABEL 同理强制注入：它不属于模型类别表，JSON 里不会有，
            # 少了这条，降级结果在图例与定量面板里会显示成「类254」。
            names[LUNG_FALLBACK_LABEL] = ("肺（降级算法）", "Lungs (fallback)")
            return names
        except Exception:
            return fallback

    def toggle_language(self):
        """切换中英文界面，然后刷新所有控件文字。"""
        self.is_english = not self.is_english
        self.update_language()
        if self.volume_hu is not None:
            self._update_hud(*self.current_3d_pos)
        else:
            self.lbl_hud.clear()

    @staticmethod
    def _retranslate_combo(combo, en_items, cn_items, e, idx=None):
        """重译纯文本下拉框，保留选中项（blockSignals 防止触发回调）。
        idx=None 时沿用下拉框当前索引；显式传入用于按外部状态（如视图 plane）恢复。"""
        if idx is None:
            idx = combo.currentIndex()
        idx = max(0, idx)
        combo.blockSignals(True); combo.clear()
        combo.addItems(en_items if e else cn_items)
        combo.setCurrentIndex(idx); combo.blockSignals(False)

    def update_language(self):
        """按当前语言(self.is_english)重译所有常驻控件文字。
        绝大多数静态文案集中在下面的 (控件, 英文, 中文) 表里——增/改一条字符串只需
        在表中加一行，避免逐行 setText 那样容易漏译（历史上曾漏译 chk_global_scope）。
        含状态/索引逻辑的控件（下拉框、播放/对比/AI 状态等）在表后单列处理。"""
        e = self.is_english
        self.btn_lang.setText("中" if e else "EN")
        self._refresh_panel_toggle()
        self.btn_help.setText('Help' if e else '帮助')
        self.btn_help.setToolTip('Help and learning (F1)' if e else '帮助与学习（F1）')
        self.btn_help.setAccessibleName(self.btn_help.toolTip())

        # 静态文案表：(控件, 英文, 中文) —— setText 类
        for w, en, cn in (
            (self.tool_btns['btn_ptr'], "Pan\nProbe", "探针\n拖拽"),
            (self.tool_btns['btn_rul'], "Ruler\nDist", "测距\n卡尺"),
            (self.tool_btns['btn_drw'], "Draw\nPath", "自由\n画笔"),
            (self.tool_btns['btn_rec'], "Rect\nCrop", "矩形\n截取"),
            (self.tool_btns['btn_las'], "Lasso\nROI", "套索\n抠图"),
            (self.tool_btns['btn_trk'], "3D\nTrack", "3D\n追踪"),
            (self.tool_btns['btn_brush'], "Seg\nBrush", "分割\n画笔"),
            (self.tool_btns['btn_erase'], "Seg\nErase", "分割\n橡皮"),
            (self.tool_btns['btn_roi'], "ROI\nStats", "ROI\n密度"),
            (self.btn_import, "Load DICOM Folder", "加载 DICOM 目录"),
            (self.btn_load_demo, "Load Demo CT", "加载内置示例 CT"),
            (self.btn_save_proj, "Save Project", "保存标注工程"),
            (self.btn_gen_sino, "Generate Sinogram", "发射射线生成弦图"),
            (self.lbl_oversample, "Sampling:", "采样密度:"),
            (self.btn_dfr, "Direct Fourier (DFR)", "直接傅里叶重建 (DFR)"),
            (self.btn_bp, "Back Projection (BP)", "反投影法 (BP - 未滤波)"),
            (self.lbl_filter_text, "Filter:", "选择滤波器:"),
            (self.btn_fbp, "Filtered BP (FBP)", "滤波反投影 (FBP) 对比"),
            (self.lbl_matrix_size, "Image Size:", "图像尺寸:"),
            (self.lbl_art_method, "Method:", "迭代方法:"),
            (self.lbl_art_iter, "Iterations:", "迭代次数:"),
            (self.btn_dmr, "Direct Matrix Recon (DMR)", "直接矩阵重建 (DMR)"),
            (self.btn_art, "Run selected iterative reconstruction", "运行所选迭代重建"),
            (self.lbl_brush, "Brush R:", "画笔半径:"),
            (self.lbl_paint_target, "Paint as:", "画笔目标:"),
            (self.btn_export_stats, "Export Working Stats CSV", "导出工作结果 CSV"),
            (self.btn_mesh3d, "Working Result · 3D Preview", "工作结果 · 三维预览"),
            (self.lbl_disclaimer,
             "⚠ AI results & organ labels are auto-inferred — for reference only, not for diagnosis.",
             "⚠ AI 结果与器官标签为自动推断，仅供参考，非诊断依据。"),
            (self.btn_model_card, "Model Card: Provenance && Limits", "模型说明卡：出处与适用边界"),
            (self.btn_adopt_ai, "Use this AI version as working result", "采用此 AI 版本为工作结果"),
            (self.btn_new_lesion, "New lesion layer", "新建病灶图层"),
            (self.btn_export_mask, "Export Working Mask (.npz)", "导出工作蒙版 (.npz)"),
            (self.btn_import_mask, "Import Working Mask (.npz)", "导入工作蒙版 (.npz)"),
            (self.btn_undo, "Undo last operation (Ctrl+Z)", "撤销上一步 (Ctrl+Z)"),
            (self.btn_phantom, "Load selected phantom", "载入所选模体"),
            # 英文原作 "Clear Mask" 漏了标注这一半，与中文不对等；此按钮两者都清，补齐
            (self.btn_clear_anno, "Clear Mask && Annotations", "清空蒙版与标注"),
            (self.btn_clear_slice, "Clear Selected Plane", "清空所选面"),
            (self.btn_reset, "Reset Display", "重置显示"),
            (self.lbl_ww_hint, "Right-drag on image to adjust WW/WL", "在图像上右键拖拽可快速调节窗宽/窗位"),
            (self.chk_overlay, "Overlay", "信息叠加"),
            (self.chk_invert, "Invert", "反色"),
            (self.chk_register, "Register", "配准"),
            (self.chk_anon, "De-ID", "脱敏"),
            (self.chk_global_scope, "Axial reference on source slices", "来源轴状层重复显示参考标记"),
            (self.btn_open_project, "Open Project", "打开工程"),
            (self.btn_project_directory, "Choose Save Directory", "选择保存目录"),
            (self.btn_show_project_directory, "Open Save Directory", "打开保存目录"),
        ):
            w.setText(en if e else cn)
        # 模体按钮文案随载入状态切换，上表登记的是"未载入"态，已载入时改写为卸下
        if getattr(self, '_phantom_img', None) is not None:
            self.btn_phantom.setText("Unload Phantom" if e else "卸下模体")

        # 分组框标题表：(分组框, 英文, 中文) —— setTitle 类
        for g, en, cn in (
            (self.grp_proj, "Projection Generation", "X射线投影生成"),
            (self.grp_algo, "Reconstruction Algorithms", "图像重建算法"),
            (self.grp_matrix, "Matrix Recon && Iterative", "直接矩阵重建 && 迭代重建"),
            (self.grp_mon, "Performance Monitor", "算法性能监控"),
            (self.grp_patient, "PATIENT INFO", "患者信息"),
            (self.grp_display, "READING", "阅片"),
            (self.grp_view, "VIEW", "视图"),
            (self.grp_followup, "FOLLOW-UP", "随访对比"),
            (self.grp_data, "DATA && PRIVACY", "数据与隐私"),
            (self.grp_ai, "AI && Working Results", "AI 与工作结果"),
            (self.grp_edit, "Layers && Annotation", "图层与标注"),
            (self.grp_registration, "Series Correspondence", "序列对应"),
            (self.grp_clear, "Clear Working Layer", "清理当前工作图层"),
        ):
            g.setTitle(en if e else cn)

        # 工具按钮悬停提示（表驱动）
        _tips = {
            'btn_ptr': ("Pan & probe — drag to pan, click to measure HU, right-drag to adjust WW/WL",
                        "探针/拖拽 — 拖动平移 | 点击测量HU值 | 右键拖拽调节窗宽窗位"),
            'btn_rul': ("Ruler — drag to measure distance (mm)", "测距卡尺 — 拖出直线测量两点距离(mm)"),
            'btn_drw': ("Freehand draw — annotate freely", "自由画笔 — 在图像上自由绘制标注"),
            'btn_rec': ("Rect crop — select ROI to export stats", "矩形截取 — 框选区域导出ROI统计"),
            'btn_las': ("Lasso ROI — crop image and measure HU", "套索抠图 — 截取多边形区域并统计 HU"),
            'btn_trk': ("3D track — track structure through slices", "3D追踪 — 框选区域执行三维连通域追踪"),
            'btn_brush': ("Seg brush — edit the source grid in any supported single-slice view; 1 voxel for exact clicks",
                          "分割画笔 — 在支持的单层三视图中编辑来源网格；1 voxel 模式逐体素精修"),
            'btn_erase': ("Seg erase — wipe mask (incl. AI errors) under the stroke",
                          "分割橡皮 — 擦除涂过处的蒙版（可清除 AI 误分割）"),
            'btn_roi': ("Ellipse ROI — measure source intensities; mm and HU only with verified calibration",
                        "椭圆 ROI — 记录区域并统计原始强度；仅在标定有效时显示毫米和 HU"),
        }
        for key, (tip_en, tip_cn) in _tips.items():
            self.tool_btns[key].setToolTip(tip_en if e else tip_cn)
        self.chk_anon.setToolTip(
            "Display/export-filename de-identification only. DICOM tags, internal project "
            "cache identifiers, and burned-in pixel text are not removed."
            if e else
            "仅隐藏屏幕与显式导出文件名；不会清除 DICOM 标签、内部工程缓存标识或像素烧录文字。")
        self.chk_global_scope.setToolTip(
            "Repeat a 2-D reference only on canonical Axial source slices. Other planes keep spatial annotations."
            if e else "仅在标准轴向来源切片上重复显示二维参考标记；其他平面仍按实际空间保存标注。")
        self.btn_reset.setToolTip("Reset layout and windowing; retain annotations and Undo."
                                 if e else "重置布局与窗宽窗位，保留标注和撤销历史。")

        self.setWindowTitle(self.edition.title_en if e else self.edition.title_zh)
        self.tabs.setTabText(0, "Clinical Mode" if e else "临床阅片")
        self.tabs.setTabText(1, "Reconstruction" if e else "重建")

        for i, title in enumerate(('Read', 'Annotate', 'Results', 'Series') if e
                                  else ('阅片', '标注', '结果', '序列')):
            self.clinical_sections.setTabText(i, title)
        self.cb_clear_view.setToolTip('Choose the visible view to clear; Undo is available.' if e
                                     else '明确选择要清空的可见视图；可用撤销恢复。')
        self._retranslate_combo(self.cb_phantom_kind,
                                ['Shepp–Logan', 'Low-contrast disks', 'Line pairs'],
                                ['Shepp–Logan', '低对比度圆盘', '线对模体'], e)
        self.lbl_fbp_interp.setText('FBP interpolation' if e else 'FBP 插值')
        self._retranslate_combo(self.cb_fbp_interp, ['Linear', 'Nearest', 'Cubic'], ['线性', '最近邻', '三次'], e)
        self._refresh_workspace_state()
        self._refresh_clear_target()

        # 保留选中索引的纯文本下拉框
        self._retranslate_combo(self.combo_oversample,
                                ["Std 1×", "High 2×", "Ultra 4×"], ["标准 1×", "高 2×", "超高 4×"], e)
        self._retranslate_combo(self.combo_layout,
                                ["1x1 Single", "1x2 Dual", "2x2 Grid"],
                                ["单窗模式 (1x1)", "双窗对比 (1x2)", "四窗矩阵 (2x2)"], e)

        # 运行耗时占位（仅占位态需重译，已有结果不动）
        if "耗时: --" in self.lbl_time.text() or "Time: --" in self.lbl_time.text():
            self.lbl_time.setText("Run Time: -- ms" if e else "运行耗时: -- ms")
        self._update_organ_stats()  # 语言切换后按新语言重渲染定量面板
        self._refresh_layer_controls()
        self._refresh_project_status()
        self._refresh_registration_controls()

        # AI 状态文案随状态机
        if self._ai_state == 'standby':
            self.lbl_ai_status.setText(self._standby_text())
        elif self._ai_state == 'running':
            self.lbl_ai_status.setText("Processing AI Pipeline..." if e else "状态: AI 引擎自动运算中...")
        elif self._ai_state == 'done':
            self.lbl_ai_status.setText(self._ai_done_text())
        elif self._ai_state == 'failed':
            self.lbl_ai_status.setText(self._ai_failed_text())
        elif self._ai_state == 'stopped':
            self.lbl_ai_status.setText(self._ai_stopped_text())

        # 状态相关按钮
        mpr_on = self.btn_mpr.isChecked()
        self.btn_mpr.setText(("MPR Link: ON" if mpr_on else "MPR Link: OFF") if e
                             else ("MPR 联动: 开启" if mpr_on else "MPR 联动: 关"))
        for b, n in zip(self.preset_btns,
                        (["Lung", "Medi", "Bone", "Vasc", "Abdo", "Brain"] if e
                         else ["肺窗", "纵隔", "骨窗", "血管", "腹部", "脑窗"]), strict=False):
            b.setText(n)
        self.btn_compare.setText(("Exit Compare" if self.compare_mode_active else "Load Comparison") if e
                                 else ("退出对比" if self.compare_mode_active else "加载对比序列"))
        self.btn_cine.setText(("⏸ Pause" if self.cine_timer.isActive() else "▶ Play") if e
                              else ("⏸ 暂停" if self.cine_timer.isActive() else "▶ 播放"))
        # Cine 速度下拉（item 带 ms 数据，单列处理）
        cs = max(0, self.cb_cine_speed.currentIndex())
        self.cb_cine_speed.blockSignals(True); self.cb_cine_speed.clear()
        for _nm, _ms in ((("Slow" if e else "慢"), 250), (("Med" if e else "中"), 120), (("Fast" if e else "快"), 50)):
            self.cb_cine_speed.addItem(_nm, _ms)
        self.cb_cine_speed.setCurrentIndex(cs); self.cb_cine_speed.blockSignals(False)

        # 每视图的平面/窗位下拉 + 显示/锁定复选（cb_plane 按 vdata['plane'] 恢复，非下拉当前索引）
        v_en = ["Global", "Lung", "Medi", "Bone", "Vasc", "Abdo", "Brain"]
        v_cn = ["跟随", "肺窗", "纵隔", "骨窗", "血管", "腹部", "脑窗"]
        plane_en = ["Axial", "Coronal", "Sagittal"]
        plane_cn = ["横断面", "冠状面", "矢状面"]
        # 厚层投影模式：Slice=单层（默认，行为同原来）/ MIP 最大 / MinIP 最小 / AIP 平均
        proj_en = ["Slice", "MIP", "MinIP", "AIP"]
        proj_cn = ["单层", "最大密度", "最小密度", "平均密度"]
        for vdata in self.views.values():
            self._retranslate_combo(vdata['cb_plane'], plane_en, plane_cn, e, idx=vdata['plane'])
            self._retranslate_combo(vdata['preset'], v_en, v_cn, e)
            self._retranslate_combo(vdata['cb_proj'], proj_en, proj_cn, e)
            vdata['sp_thick'].setSuffix(" sl" if e else " 层")
            vdata['sp_thick'].setToolTip("Slab thickness in slices" if e else "投影层块厚度（层数）")
            vdata['chk_anno'].setText("Anno" if e else "显示")

        # 三个解析重建按钮的「为什么禁用」提示（DMR/ART 自造弦图故不在此列）
        for _b in (self.btn_dfr, self.btn_bp, self.btn_fbp):
            _b.setToolTip("Generate the sinogram first — this algorithm reconstructs from it" if e
                          else "需要先点「发射射线生成弦图」——本算法由弦图反解图像")
        # 学习式重建按钮：文案与「为什么禁用 / 有什么限制」的说明都要随语言切换
        self.btn_dl.setText("DL Recon (CNN post-processing)" if e else "深度学习重建 (CNN 后处理)")
        if getattr(self, '_dl_model_ready', False):
            self.btn_dl.setToolTip(
                (f"Generate the sinogram first.\nNote: the model was trained at "
                 f"{RECON_DL_VIEWS} views; other view counts degrade the result.\n"
                 f"Input is forced to Ram-Lak (ramp) FBP — smoothing filters have already "
                 f"discarded the detail, which the network cannot recover.") if e else
                (f"先点「发射射线生成弦图」。\n注意：模型在 {RECON_DL_VIEWS} 视角下训练，"
                 f"用于其他视角数时效果会打折。\n输入强制为 Ram-Lak(ramp) 的 FBP —— "
                 f"平滑滤波器已把细节滤掉，网络无从恢复。"))
        elif not self.edition.enable_recon_dl:
            self.btn_dl.setToolTip(
                "DL reconstruction is not included in this edition." if e
                else "当前版本未包含深度学习重建模块。")
        else:
            self.btn_dl.setToolTip(
                (f"Model models/recon_dl_v{RECON_DL_VIEWS}.onnx not found, or onnxruntime "
                 f"is missing. Train and export it via experiments/recon_dl.py.") if e else
                (f"未找到模型 models/recon_dl_v{RECON_DL_VIEWS}.onnx，或未安装 onnxruntime。\n"
                 f"可用 experiments/recon_dl.py 训练并导出。"))

        self._sync_view_controls()
        self._refresh_patient_info()   # 脱敏占位文字随语言刷新
        self.on_slice_changed(self.slider_slice.value())
        self._refresh_recon_empty_states()

    def on_tab_changed(self, index):
        """Tab 切换回调：在临床阅片和重建实验室之间切换。

        反闪烁设计：setUpdatesEnabled(False) 屏蔽所有绘制事件，整个切换过程只产生最终
        一帧；try/finally 确保异常时 UI 也能恢复正常刷新。具体进入 / 退出逻辑分别
        委托给 _enter_recon_mode / _exit_recon_mode。
        """
        self._stop_cine()   # 切 Tab 停止 Cine 播放
        is_recon = (self.tabs.widget(index) is self.tab_recon)
        # 切到重建实验室前先退出对比模式（对比是临床模式专属，还原布局避免冲突）
        if is_recon and self.compare_mode_active:
            self._exit_compare_mode()
        self.recon_mode_active = is_recon
        self.setUpdatesEnabled(False)
        try:
            if self.recon_mode_active:
                self._enter_recon_mode()
            else:
                self._exit_recon_mode()
        finally:
            self.setUpdatesEnabled(True)

    def _apply_grid_visibility(self, mode):
        """根据布局模式（0=单窗，1=双窗，2=四窗）调整 V2/V3/V4 与 bottom_splitter 可见性。
        仅处理 show/hide，不设置 splitter 尺寸；由调用方按上下文决定同步 / 异步执行 setSizes，
        避免在闪烁控制（setUpdatesEnabled）外多调用一次 setSizes 引发额外重绘。
        """
        vs = [self.views[i]['container'] for i in range(1, 5)]
        if mode == 0:
            vs[1].hide(); vs[2].hide(); vs[3].hide(); self.bottom_splitter.hide()
        elif mode == 1:
            vs[1].show(); vs[2].hide(); vs[3].hide(); self.bottom_splitter.hide()
        else:
            vs[1].show(); vs[2].show(); vs[3].show(); self.bottom_splitter.show()

    def _apply_grid_sizes(self, mode):
        """根据布局模式设置 splitter 尺寸（1=均分上行，2=三个 splitter 全部均分；0=无）。"""
        if mode == 1:
            self.top_splitter.setSizes([1000, 1000])
        elif mode == 2:
            self.top_splitter.setSizes([1000, 1000])
            self.bottom_splitter.setSizes([1000, 1000])
            self.main_splitter.setSizes([1000, 1000])

    def set_view_title(self, vid, title):
        """更新指定视图工具栏中的标题标签文字。
        直接使用 create_independent_view 中缓存的 label 引用，避免每次 findChild 遍历视图树。
        """
        try:
            self.views[vid]['title_label'].setText(title)
            self.views[vid]['title_label'].setToolTip(title)
        except Exception as e:
            print(f"Warning: set_view_title V{vid}: {e}")

    def on_window_changed_by_mouse(self, delta_ww, delta_wl):
        """右键拖拽调节窗宽/窗位。
        拖拽时若当前视图使用预设窗（非"跟随"），自动重置为全局跟随模式，
        防止预设窗覆盖手动调节的值（否则 update_display 会用预设覆盖 slider）。
        """
        if not self.dicom_datasets or self.recon_mode_active:
            return
        new_ww = max(self.slider_ww.minimum(), min(self.slider_ww.maximum(), self.slider_ww.value() + delta_ww))
        new_wl = max(self.slider_wl.minimum(), min(self.slider_wl.maximum(), self.slider_wl.value() + delta_wl))
        self.set_window(new_ww, new_wl)

    def _follow_global_window(self):
        """所有可见视图先退出独立窗位，再渲染本次全局操作。"""
        for vdata in self.views.values():
            if vdata['container'].isHidden():
                continue
            if vdata['preset'].currentText() not in ["Global", "跟随"]:
                # blockSignals 防止 setCurrentIndex 触发 update_display 重入
                with QSignalBlocker(vdata['preset']):
                    vdata['preset'].setCurrentIndex(0)

    def _on_global_window_changed(self):
        self._follow_global_window()
        self.update_display()

    def change_active_tool(self, tid):
        """切换全局工具，并同步更新所有视图的 current_tool，确保各视图行为一致。"""
        if hasattr(self, 'btn_pick_object'):
            self.btn_pick_object.setChecked(False)
            self.btn_outline_object.setChecked(False)
        self.active_tool = tid
        if tid in (TOOL_SEG_BRUSH, TOOL_SEG_ERASE) and hasattr(self, "clinical_sections"):
            self.clinical_sections.setCurrentIndex(1)
        for v in self.views.values():
            if v['view'].current_tool != tid:
                v['view'].cancel_interaction()
            v['view'].current_tool = tid
            v['view'].annotation_enabled = self._view_editable(v)

    def _view_editable(self, vd):
        source = self._active_source
        return (not self._leaving_document and self.volume_hu is not None and not self.recon_mode_active and not self.compare_mode_active
                and self._display_layer_id is None
                and (source is None or source.source_binding is not None)
                and vd['cb_proj'].currentIndex() == 0
                and (vd['chk_anno'].isChecked() or vd['view'].current_tool in (TOOL_CROP, TOOL_RECT_CROP))
                and (vd['plane'] == AXIAL or
                     (self._anatomical_mpr_available() and
                      vd['view'].current_tool in (TOOL_POINTER, TOOL_SEG_BRUSH, TOOL_SEG_ERASE,
                                                  TOOL_RULER, TOOL_DRAW, TOOL_ROI))))

    def _cancel_view_interactions(self):
        for vd in self.views.values():
            vd['view'].cancel_interaction()

    def _set_brush_radius(self, r):
        """同步所有视图的分割修正画笔/橡皮半径。"""
        for v in self.views.values():
            v['view'].brush_radius = r

    def keyPressEvent(self, event):
        """键盘翻片：↓/PageDown 下一层，↑/PageUp 上一层，空格切换 Cine，Ctrl+Z 撤销分割编辑。"""
        if event.key() == Qt.Key_Escape and self.btn_pick_object.isChecked():
            self.btn_pick_object.setChecked(False)
            event.accept()
            return
        if event.matches(QKeySequence.Undo) or (event.key() == Qt.Key_Z and (event.modifiers() & Qt.ControlModifier)):
            self._undo_mask_edit(); return
        if self.volume_hu is not None and not self.recon_mode_active:
            k = event.key()
            if k in (Qt.Key_Down, Qt.Key_PageDown):
                self.slider_slice.setValue(min(self.slider_slice.value() + 1, self.slider_slice.maximum())); return
            if k in (Qt.Key_Up, Qt.Key_PageUp):
                self.slider_slice.setValue(max(self.slider_slice.value() - 1, 0)); return
            if k == Qt.Key_Space:
                self.toggle_cine(); return
        super().keyPressEvent(event)

    def reset_all_states(self):
        """重置显示、布局和重建缓存；标注、图层与 Undo 保留。
        注意：仅在临床阅片模式（非重建实验室）下调用 update_display，
        避免在重建实验室中意外清空正在查看的重建结果。
        """
        self._stop_cine()               # 重置时停止 Cine 播放
        self._cancel_view_interactions()
        self._invalidate_running_ai()
        self._ai_state = 'standby'
        self.lbl_ai_status.setStyleSheet("color: #8B949E; font-weight: bold;")
        self.lbl_ai_status.setText(self._standby_text())
        if self.compare_mode_active:
            self._exit_compare_mode()   # 重置时退出对比模式
        # 布局复位仅在临床模式：recon 模式需保持 2x2，改 combo_layout 会隐藏 V2/3/4
        if not self.recon_mode_active:
            self.combo_layout.setCurrentIndex(0)
        self.set_window(*self._default_window)
        self.tool_btns['btn_ptr'].setChecked(True); self.change_active_tool(0)
        self._hidden_organs.clear()
        self.lbl_hud.setText("")     # 清除光标 HUD 残留文本
        self.lbl_hu_value.setText("")
        with QSignalBlocker(self.chk_invert):
            self.chk_invert.setChecked(False)
        self._update_organ_stats()  # 蒙版已清，定量面板同步清空
        self.btn_mpr.setChecked(False)
        self._invalidate_recon_results()
        self._sync_view_controls()
        self._last_recon_img = None
        for b in [self.btn_dfr, self.btn_bp, self.btn_fbp, self.btn_dl]: b.setEnabled(False)
        # DMR/迭代重建不依赖弦图；判据统一由 _sync_matrix_buttons 给出
        # （模体也是合法源图，见该方法的说明）
        self._sync_matrix_buttons()
        for v in self.views.values():
            with QSignalBlocker(v['cb_proj']), QSignalBlocker(v['sp_thick']):
                v['cb_proj'].setCurrentIndex(0)
                v['sp_thick'].setValue(1)
            v['cb_plane'].setCurrentIndex(AXIAL)
            v['preset'].setCurrentIndex(0)
            v['chk_anno'].setChecked(True)
            v['view']._user_zoomed = False
            v['view'].fitInView(v['view'].scene.sceneRect(), Qt.KeepAspectRatio)
        self._sync_view_controls()
        if not self.recon_mode_active:
            self.update_display()

    def set_window(self, ww, wl):
        """一次提交 WW/WL 与跟随状态；值相同也必须渲染，不能依赖 valueChanged。"""
        self._follow_global_window()
        with QSignalBlocker(self.slider_ww), QSignalBlocker(self.slider_wl):
            self.slider_ww.setValue(ww)
            self.slider_wl.setValue(wl)
        self.update_display()

    def _configure_window_range(self):
        """加载成功后按显示单位设置范围；只配置控件，不转换体素或开放 HU 功能。"""
        ww, wl, low, high, max_width = 1500, -500, -1200, 1200, 4000
        if not self._ct_windows_available():
            padding = [(_int_tag(d, 'PixelPaddingValue', None),
                        _int_tag(d, 'PixelPaddingRangeLimit', None)) for d in self.dicom_datasets]
            ww, wl, low, high, max_width = raw_display_window(self.volume_hu, padding)
        self._default_window = (ww, wl)
        with QSignalBlocker(self.slider_ww), QSignalBlocker(self.slider_wl):
            self.slider_ww.setRange(1, max_width)
            self.slider_wl.setRange(low, high)
            self.slider_ww.setValue(ww)
            self.slider_wl.setValue(wl)

    def _standby_text(self):
        if self.volume_hu is not None:
            source = getattr(self, '_active_source', None)
            if source is not None and source.modality == 'MR' and source.source_binding:
                return ('MR manual annotations available; the CT organ model does not apply' if self.is_english
                        else 'MR 手工标注可用；当前 CT 器官模型不适用')
            if not self.hu_calibrated:
                if self._ct_preview_scale is not None:
                    return ("Window preview available; HU unavailable for AI / quantification" if self.is_english
                            else "可调窗预览；HU 未确认，AI / 定量不可用")
                return ("Viewer only — raw stored values; HU unavailable" if self.is_english
                        else "仅阅片 — 原始存储值；HU 不可用")
            if not all((self.canonical_orientation, self.inplane_spacing_valid,
                        self.uniform_z_geometry_valid)):
                return ("Viewer only — DICOM geometry is not AI-compatible" if self.is_english
                        else "仅阅片 — DICOM 几何不满足 AI 条件")
        return "Status: Standby" if self.is_english else "状态: 待机中"

    def _ct_windows_available(self):
        """显示能力与 AI / 定量所需的 HU 证明分开，不能用预览结果开放后者。"""
        return self.hu_calibrated or self._ct_preview_scale is not None

    def _anatomical_mpr_available(self):
        if self._active_source is not None:
            return self._active_source.affine is not None
        return all((self.canonical_orientation, self.inplane_spacing_valid,
                    self.uniform_z_geometry_valid))

    def _sync_view_controls(self):
        """统一模式与能力对控件的影响，避免返回 Tab / 重译时恢复无效操作。"""
        e = self.is_english
        loaded = self.volume_hu is not None
        source_bound = self._active_source is None or self._active_source.source_binding is not None
        clinical = not self.recon_mode_active
        independent = clinical and not self.compare_mode_active
        self._refresh_clear_target()
        self._refresh_mask_io_controls()
        self.btn_clear_anno.setEnabled(loaded and independent and source_bound and self._display_layer_id is None)
        self.btn_cine.setEnabled(loaded and clinical and self.volume_hu.shape[0] > 1)
        self.cb_cine_speed.setEnabled(self.btn_cine.isEnabled())
        for control in (self.slider_slice, self.slider_ww, self.slider_wl, self.chk_invert):
            control.setEnabled(loaded and clinical)
        anatomical = loaded and self._anatomical_mpr_available()
        self.btn_mpr.setEnabled(anatomical and independent)
        self.btn_compare.setEnabled(loaded and self.hu_calibrated and anatomical
                                    and self.canonical_orientation and clinical)
        self.chk_overlay.setEnabled(loaded and independent)
        # 对比 / 重建 handler 不接收临床标注，入口也必须同步禁用，避免画完无声丢弃。
        for key, button in self.tool_btns.items():
            available = loaded and independent and source_bound and self._display_layer_id is None
            if key == 'btn_ptr':
                available = True
            elif key in ('btn_rul', 'btn_roi'):
                if self.study_document is None:
                    available &= self.inplane_spacing_valid
                    if key == 'btn_roi':
                        available &= self.hu_calibrated
            elif key in ('btn_rec', 'btn_las'):
                available &= self.hu_calibrated and self.inplane_spacing_valid
            elif key == 'btn_trk':
                available &= self.hu_calibrated and anatomical and self.canonical_orientation
            button.setEnabled(available)
        selected = self.tool_btn_group.checkedButton()
        if selected is not None and not selected.isEnabled():
            for vd in self.views.values():
                vd['view'].cancel_ruler_preview()
            self.tool_btns['btn_ptr'].setChecked(True)
            self.change_active_tool(TOOL_POINTER)
        on = self.btn_mpr.isChecked()
        self.btn_mpr.setText(("MPR Link: ON" if on else "MPR Link: OFF") if e
                            else ("MPR 联动: 开启" if on else "MPR 联动: 关"))
        if not loaded:
            reason = "Load a DICOM series first." if e else "请先加载 DICOM 序列。"
        elif getattr(self, '_active_source', None) is not None and self._active_source.modality == 'MR':
            reason = ('MR intensity uses stored units. Adjust WW/WL for display; CT window presets do not apply.'
                      if e else 'MR 使用原始强度单位，可调节 WW/WL 显示；肺窗等 CT 预设不适用。')
        elif self._ct_preview_scale is not None and not self.hu_calibrated:
            reason = ("Window preview available. HU units unconfirmed; AI and HU measurements unavailable."
                      if e else "可直接使用下方窗预设。HU 单位未确认，当前仅作显示预览。")
        elif not self.hu_calibrated:
            reason = ("HU unavailable: CT presets are disabled. Adjust WW/WL to view raw values."
                      if e else "HU 单位未确认，肺窗等预设已禁用。可用 WW/WL 滑条调节原始灰度。")
        else:
            reason = ""
        self.lbl_window_status.setText(reason)
        self.lbl_window_status.setVisible(bool(reason))
        color = '#8BAAB8' if self._ct_preview_scale is not None else '#E9B949'
        self.lbl_window_status.setStyleSheet(f"color: {color}; font-size: 11px;")
        for button in self.preset_btns:
            button.setEnabled(loaded and self._ct_windows_available() and clinical)
            button.setToolTip(reason or ("Apply to visible views" if e else "应用到当前可见视图"))
        for vd in self.views.values():
            vd['view'].annotation_enabled = self._view_editable(vd)
            vd['cb_plane'].setVisible(independent and (anatomical or self.canonical_orientation))
            vd['cb_plane'].setEnabled(anatomical and independent)
            for key in ('preset', 'chk_anno', 'cb_proj', 'sp_thick'):
                vd[key].setVisible(independent)
            vd['preset'].setEnabled(loaded and self._ct_windows_available() and independent)
            vd['preset'].setToolTip(("Use the WW/WL controls on the right in comparison mode."
                                     if e else "对比模式请使用右侧统一窗宽/窗位。")
                                    if self.compare_mode_active else reason)
            vd['chk_anno'].setEnabled(loaded and independent)
            projection_available = loaded and independent and self.canonical_orientation
            vd['cb_proj'].setEnabled(projection_available)
            vd['sp_thick'].setEnabled(projection_available and vd['cb_proj'].currentIndex() != 0)
            # 临时进入重建/对比只禁用控件；来源本身不支持投影时才重置选择。
            if not loaded or not self.canonical_orientation:
                with QSignalBlocker(vd['cb_proj']):
                    vd['cb_proj'].setCurrentIndex(0)
            vd['toolbar'].refresh_layout()

    def _view_annotation_visibility_changed(self, vid):
        vd = self.views[vid]
        if not vd['chk_anno'].isChecked():
            vd['view'].cancel_interaction()
        vd['view'].annotation_enabled = self._view_editable(vd)
        self.update_display()

    def explain_annotation_unavailable(self):
        view = self.sender()
        if any(vd['view'] is view and not vd['chk_anno'].isChecked() for vd in self.views.values()):
            self.statusBar().showMessage("Show annotations in this view to edit" if self.is_english
                                         else "请先开启本视图的「显示」再编辑标注", 4000)
            return
        QMessageBox.information(self, "Annotation" if self.is_english else "标注",
            "Editing requires a verified source identity and a supported single-slice view."
            if self.is_english else "编辑需要可验证的来源身份及受支持的单层视图；身份不足时无法安全保存标注。")

    def switch_layout(self, m):
        # 同一帧完成显隐、尺寸与补画；不留下跨功能区执行的旧布局回调。
        # 隐藏的MPR图在重建往返后需重新绘制；补图的尺寸变化不能覆盖原观察位置。
        cameras = {vid: self._capture_view_camera(vd['view']) for vid, vd in self.views.items()
                   if vd['container'].isHidden() and vd['view']._user_zoomed}
        self.setUpdatesEnabled(False)
        try:
            self._apply_grid_visibility(m)
            self._apply_grid_sizes(m)
            self.update_display()
            for vid, camera in cameras.items():
                if not self.views[vid]['container'].isHidden():
                    self._restore_view_camera(self.views[vid]['view'], camera)
            for vd in self.views.values():
                v = vd['view']
                px = v.image_item.pixmap()
                if not vd['container'].isHidden() and px and not px.isNull():
                    v.fit_if_idle()
        finally:
            self.setUpdatesEnabled(True)

    def load_data(self, path):
        """先完整解码独立候选，再接入检查；失败/取消不改主文档。"""
        candidate = read_series_directory(path)
        if not candidate.series:
            QMessageBox.warning(self, "Load Failed" if self.is_english else "加载失败",
                                '\n'.join(candidate.warnings))
            return
        studies = sorted({source.study_uid for source in candidate.series})
        study_uid = studies[0]
        if len(studies) > 1:
            study_uid, accepted = QInputDialog.getItem(
                self, 'Select study' if self.is_english else '选择检查',
                'StudyInstanceUID', studies, 0, False)
            if not accepted:
                return
        sources = [source for source in candidate.series if source.study_uid == study_uid]
        doc = self.study_document
        if doc is None or not study_uid or doc.study_uid != study_uid:
            project_path = self._project_path_for_study(study_uid)
            if os.path.isfile(project_path):
                doc = self._read_project_candidate(project_path)
                if doc is None:
                    return
            else:
                doc = StudyDocument(study_uid)
        try:
            doc.attach_sources(sources)
        except ValueError as exc:
            QMessageBox.warning(self, 'Source mismatch' if self.is_english else '来源不匹配', str(exc))
            return
        if doc is not self.study_document and not self._prepare_document_leave():
            return
        self._remember_active_series()
        self._bind_project_document(doc)
        self._record_source_directory(path, sources)
        self.active_series_uid = None
        preferred = max(sources, key=lambda source: source.volume.shape[0])
        uid = next(uid for uid, record in doc.series.items() if record.source is preferred)
        self._refresh_series_selector()
        self._activate_series(uid)
        self._refresh_project_status()
        self._on_document_changed(doc)
        if candidate.warnings:
            QMessageBox.warning(self, 'Some images skipped' if self.is_english else '部分影像未载入',
                                '\n'.join(candidate.warnings))

    def _refresh_series_selector(self):
        with QSignalBlocker(self.combo_series):
            self.combo_series.clear()
            if self.study_document:
                for uid, record in self.study_document.series.items():
                    source = record.source
                    name = str(getattr(source.datasets[0], 'SeriesDescription', '') or '') if source else ''
                    title = f'{source.modality} · {name or uid[-12:]}' if source else f'{uid[-12:]} · offline'
                    self.combo_series.addItem(title, uid)
            self.combo_series.setEnabled(self.combo_series.count() > 1)

    def _on_series_selected(self, index):
        uid = self.combo_series.itemData(index)
        if uid is not None and uid != self.active_series_uid:
            self._activate_series(uid, link_cursor=True)

    def _remember_active_series(self):
        doc = self.study_document
        if doc is None or self.active_series_uid not in doc.series:
            return
        record = doc.series[self.active_series_uid]
        record.working_mask, record.confidence = self.volume_mask, self.volume_conf
        record.annotations = self.global_annotations
        record.cursor = list(self.current_3d_pos)
        record.ai_status = {name: getattr(self, name, None) for name in (
            '_ai_state', '_ai_time_ms', '_ai_fallback', '_ai_resampled', '_mask_cache_clear_requested')}

    def _activate_series(self, uid, *, link_cursor=False):
        record = self.study_document.series[uid]
        source = record.source
        if source is None:
            QMessageBox.information(self, 'Source unavailable' if self.is_english else '来源未连接',
                                    'Reconnect the source DICOM series first.' if self.is_english
                                    else '请先重新连接并验证该序列的 DICOM 来源。')
            return
        old_uid = self.active_series_uid
        self.btn_pick_object.setChecked(False)
        self._cancel_series_registration()
        linked_cursor = None
        if link_cursor and self.chk_series_location.isChecked() and old_uid in self.study_document.series:
            try:
                from series_registration import transfer_cursor
                old_source = self.study_document.series[old_uid].source
                result = self._series_link_result(old_uid, uid)
                linked_cursor = transfer_cursor(old_source, source, self.current_3d_pos, result)
            except (ValueError, KeyError, TypeError, AttributeError):
                pass  # 无可靠对应时保留目标序列原位置，不夹到目标体积边缘。
        self._remember_active_series()
        self._stop_cine()
        self._cancel_view_interactions()
        self._invalidate_running_ai()
        if self.compare_mode_active:
            self._exit_compare_mode()
        self._invalidate_recon_results()
        self.active_series_uid, self._active_source = uid, source
        self.dicom_datasets = list(source.datasets)
        self.volume_hu, self.series_geometry = source.volume, source.geometry
        self.volume_mask, self.volume_conf = record.working_mask, record.confidence
        self._display_layer_id = None
        self.global_annotations, self._mask_undo = record.annotations, []
        self.current_3d_pos = list(linked_cursor if linked_cursor is not None else record.cursor)
        self._hidden_organs.clear()
        self._organ_stats = []
        self._ct_preview_scale = None if source.geometry.hu_calibrated else ct_preview_rescale(source.datasets)
        if self._ct_preview_scale is not None:
            slope, intercept = self._ct_preview_scale
            with np.errstate(over='ignore', invalid='ignore'):
                bounds = np.array([source.volume.min(), source.volume.max()], dtype=float) * slope + intercept
            if not np.all(np.isfinite(bounds)):
                self._ct_preview_scale = None
        self._mask_cache_clear_requested = False
        for name, value in record.ai_status.items():
            setattr(self, name, value)
        self._refresh_patient_info()
        with QSignalBlocker(self.slider_slice):
            self.slider_slice.setRange(0, source.volume.shape[0] - 1)
            self.slider_slice.setValue(self.current_3d_pos[0])
        with QSignalBlocker(self.combo_series):
            self.combo_series.setCurrentIndex(self.combo_series.findData(uid))
        self.lbl_hu_value.setText("")
        self.lbl_hud.setText("")
        # 匿名 token 只与本次成功 load session 绑定，不由 PatientID/UID/hash 推导。
        self._anon_session_nonce = secrets.token_hex(6)
        self._apply_series_capabilities()
        self._configure_window_range()
        self._update_organ_stats()  # 清掉前序列的可见定量和导出状态，不只清 Python 列表
        pid = str(getattr(source.datasets[0], 'PatientID', 'N/A'))
        if not record.visited:
            self._load_annotations_json(pid)
        ai_semantics_valid = all((source.source_binding, self.hu_calibrated, self.canonical_orientation,
                                  self.inplane_spacing_valid, self.uniform_z_geometry_valid))
        mask_restored = self._load_saved_mask(pid) if ai_semantics_valid and not record.visited else False

        self.on_slice_changed(self.current_3d_pos[0])
        # 无需等待下一次 mouse move：用新序列中心体素和新 capability 立即重建 HUD；
        # probe 则保持空白，直到用户在新序列上真实探测。
        self._update_hud(*self.current_3d_pos)
        self._sync_matrix_buttons()
        for vd in self.views.values():
            vd['view']._user_zoomed = False   # 新病例回到适配状态
        # 延迟 100ms 做 fitInView，确保 Qt 已完成首次绘制布局再计算缩放
        QTimer.singleShot(100, lambda: [
            vd['view'].fit_if_idle()
            for vd in self.views.values() if not vd['container'].isHidden()
        ])
        if record.visited:
            self._ai_state = record.ai_status.get('_ai_state', 'standby')
            if self._ai_state == 'running':
                self._ai_state = 'stopped'
            self.update_language()
        elif mask_restored:
            # 已从磁盘恢复分割，跳过 ~100s 的 AI 重算。但仍必须作废上一序列可能还在跑的
            # 推理并推进代次——否则它完成时会盖掉这份刚恢复的蒙版（见 _invalidate_running_ai）。
            self._invalidate_running_ai()
            self._ai_state = 'done'
            self._ai_time_ms = 0.0
            self.lbl_ai_status.setStyleSheet("color: #00FF00; font-weight: bold;")
            self.lbl_ai_status.setText(self._ai_done_text())
            self._update_organ_stats()
        elif ai_semantics_valid:
            self._kickoff_ai()
        else:
            # viewer-only 仍显示可解码像素，但不得把未知/非 canonical 几何送入器官 AI。
            self._invalidate_running_ai()
            self._ai_state = 'standby'
            self.lbl_ai_status.setStyleSheet("color: #F1C40F; font-weight: bold;")
            self.lbl_ai_status.setText(self._standby_text())
            self.btn_export_stats.setEnabled(False)
            self.btn_mesh3d.setEnabled(False)
        record.visited = True
        self._remember_active_series()
        self._refresh_layer_controls()
        self._refresh_registration_controls()
        if link_cursor and old_uid is not None:
            self.cb_reference_series.setCurrentIndex(self.cb_reference_series.findData(old_uid))

    def _apply_series_capabilities(self):
        """把纯 geometry contract 映射为本次序列可用的产品能力。"""
        geometry = self.series_geometry
        self.hu_calibrated = geometry.hu_calibrated
        self.canonical_orientation = geometry.canonical_orientation
        self.inplane_spacing_valid = geometry.inplane_spacing_valid
        self.uniform_z_geometry_valid = geometry.uniform_z_geometry_valid
        anatomical_mpr = self._anatomical_mpr_available()
        self.btn_mpr.setEnabled(anatomical_mpr)
        for vdata in self.views.values():
            # 非 canonical 输入只显示 acquisition/source voxel plane；数组轴不能改名为
            # Axial/Coronal/Sagittal，也不能让下拉框进入伪解剖重切面。
            vdata['cb_plane'].setEnabled(anatomical_mpr)
            vdata['cb_plane'].setVisible(anatomical_mpr or self.canonical_orientation)
            vdata['preset'].setEnabled(self._ct_windows_available())
            if not self._ct_windows_available():
                # disabled 只阻止新交互，不会清掉上一序列已选中的 Lung/Bone 等文本；
                # 必须主动回到 Global，避免 raw stored values 继续套用 CT-specific WW/WL。
                vdata['preset'].blockSignals(True)
                vdata['preset'].setCurrentIndex(0)
                vdata['preset'].blockSignals(False)
            if not anatomical_mpr:
                vdata['plane'] = AXIAL
                vdata['cb_plane'].setCurrentIndex(AXIAL)
        for button in self.preset_btns:
            button.setEnabled(self._ct_windows_available())
        if not anatomical_mpr:
            self.btn_mpr.setChecked(False)
        self.tool_btns['btn_rul'].setEnabled(self.inplane_spacing_valid)
        if not self.inplane_spacing_valid:
            # disabled 按钮不会撤销已经激活的工具；旧 Ruler 会继续让各 view 用显示用
            # (1,1) unitless spacing 计算并标成 mm，因此必须同步回到 Pointer。
            for vdata in self.views.values():
                vdata['view'].cancel_ruler_preview()
            self.tool_btns['btn_ptr'].setChecked(True)
            self.change_active_tool(TOOL_POINTER)
        for key in ('btn_rec', 'btn_roi'):
            self.tool_btns[key].setEnabled(self.hu_calibrated and self.inplane_spacing_valid)
        self.tool_btns['btn_trk'].setEnabled(all((self.hu_calibrated,
                                                 self.canonical_orientation,
                                                 self.inplane_spacing_valid,
                                                 self.uniform_z_geometry_valid)))
        self.btn_compare.setEnabled(all((self.hu_calibrated, self.canonical_orientation,
                                         self.inplane_spacing_valid,
                                         self.uniform_z_geometry_valid)))
        # setEnabled(False) 不会退出已经选中的工具；数据能力变化必须同步交互模式。
        selected = self.tool_btn_group.checkedButton()
        if selected is not None and not selected.isEnabled():
            self.tool_btns['btn_ptr'].setChecked(True)
            self.change_active_tool(TOOL_POINTER)
        self._sync_view_controls()

    def _read_dicom_dir(self, path):
        """兼容旧脚本的单序列读取接口；主界面使用完整检查候选事务。"""
        candidate = read_series_directory(path)
        if not candidate.series:
            return False
        source = max(candidate.series, key=lambda item: len(item.datasets))
        self.dicom_datasets = list(source.datasets)
        self.series_geometry = source.geometry
        return True

    def _build_volume_hu(self):
        """旧脚本的单序列初始化适配；与主加载共用解码、HU 和来源契约。"""
        try:
            source = SeriesVolume.from_datasets(self.dicom_datasets)
        except (ValueError, TypeError, AttributeError):
            return None
        pid = str(getattr(source.datasets[0], 'PatientID', 'N/A'))
        self._active_source = source
        postdecode = source.geometry
        self.series_geometry = postdecode
        self.dicom_datasets = list(source.datasets)
        self.volume_hu = source.volume
        self._refresh_patient_info()
        # 缺单位时只为显示保留线性变换；存储数组、HU 判定与所有分析入口原样保留。
        # 只在 decode 完成后安装，失败加载不得覆盖旧序列的预览状态。
        self._ct_preview_scale = (None if postdecode.hu_calibrated
                                  else ct_preview_rescale(self.dicom_datasets))
        if self._ct_preview_scale is not None:
            slope, intercept = self._ct_preview_scale
            with np.errstate(over='ignore', invalid='ignore'):
                bounds = np.array([self.volume_hu.min(), self.volume_hu.max()], dtype=float) * slope + intercept
            if not np.all(np.isfinite(bounds)):
                self._ct_preview_scale = None
        self.volume_mask = np.zeros_like(self.volume_hu, dtype=np.uint8)
        self._mask_cache_clear_requested = False  # 新序列的全零 mask 只是 AI placeholder
        # 换序列必须一并作废置信度：两个序列 shape 常常相同（都是 512²），
        # quantify 的 shape 校验挡不住，旧序列的置信度会被安到新序列头上
        self.volume_conf = None
        self.global_annotations = {'all': []}
        self._hidden_organs.clear()   # 换病例时清除上一例的图例隐藏状态
        self._mask_undo = []          # 换病例清撤销栈，防止旧切片号越界访问新蒙版
        # 定量结果同样属于上一例：不清的话，走 _kickoff_ai 的那 ~100 秒里，患者面板与
        # 影像已是新病例、而定量面板与「导出定量 CSV」仍是上一例的体积/HU——导出的文件
        # 名用新 pid，内容却是旧病例，事后无从分辨。mask_restored 分支之所以看不出问题，
        # 是因为它紧接着调了 _update_organ_stats()；_kickoff_ai 分支要等推理回调才调。
        self._organ_stats = []
        z, y, x = self.volume_hu.shape
        # 默认将 3D 光标定位在体积中心（中间切片、中间行、中间列）
        self.current_3d_pos = [z // 2, y // 2, x // 2]
        # 新 volume 与旧 capability / 模式尚未完成切换，不让 valueChanged 提前渲染。
        with QSignalBlocker(self.slider_slice):
            self.slider_slice.setRange(0, z - 1)
            self.slider_slice.setValue(z // 2)
        return pid

    def _invalidate_running_ai(self):
        """作废仍在运行的推理并推进代次，返回新代次。

        【换数据时无论要不要启动新推理，都必须调用】这两件事原本只写在 _kickoff_ai 里，
        而 load_data 在磁盘已有缓存蒙版时会跳过 _kickoff_ai 直接用恢复的结果。后果有二：
        上一序列的推理继续跑到底（~8.8GB 不释放），而且代次没变——它完成时
        on_auto_ai_finished 的 generation 比对会【放行】，旧序列的蒙版覆盖掉新序列刚从
        磁盘恢复的那份，界面还照常显示绿色的「检出 N 个器官」。shape 比对也挡不住：
        两个序列常常都是 512²。触发条件是用户在那 ~100 秒里重新加载一次目录。
        """
        if self.ai_thread is not None and self.ai_thread.isRunning():
            self.ai_thread.cancel()
        if hasattr(self, 'cancel_candidate_mask_worker'):
            self.cancel_candidate_mask_worker()
        self._ai_generation += 1
        return self._ai_generation

    def _kickoff_ai(self):
        """启动后台 AI 推理。
        每次加载新数据时自增 generation 计数器；旧 AI 线程回调时若 generation 不匹配则静默
        丢弃结果，防止旧数据覆盖新数据的蒙版（竞态条件保护）。
        并作废上一个仍在运行的推理线程，避免多个 ~8.8GB 推理并发叠加导致内存翻倍/OOM。
        """
        if getattr(self, '_leaving_document', False) or (getattr(self, '_active_source', None) is not None and self._active_source.source_binding is None):
            return
        gen = self._invalidate_running_ai()
        self._mask_cache_clear_requested = False  # AI pending 的全零 mask 不是用户 explicit empty
        self._ai_state = 'running'
        self.lbl_ai_status.setStyleSheet("color: #F1C40F; font-weight: bold;")
        self.lbl_ai_status.setText("Processing AI Pipeline..." if self.is_english else "状态: AI 引擎自动运算中...")
        # lambda 中用 g=gen 捕获当前 generation 值（闭包变量，防止后续自增影响比对）
        # 体素物理间距 (z, y, x)：引擎据此重采样到模型的训练 spacing（nnU-Net 推理契约）。
        # 必经 _dcm_float——畸形 DICOM 的 None/非有限值会让 float() 直接崩，且此处一旦
        # 拿到坏值，重采样会按错误的物理尺寸缩放，比不重采样更糟。
        ds0 = self.dicom_datasets[0] if self.dicom_datasets else None
        spacing = None if ds0 is None else (
            self._slice_spacing(),
            self._dcm_float(ds0, 'PixelSpacing', 0.0, idx=0),
            self._dcm_float(ds0, 'PixelSpacing', 0.0, idx=1))
        if spacing is not None and not all(s > 0 for s in spacing):
            spacing = None      # 缺 tag 或值非法 → 视作未知，引擎自会跳过重采样
        ai_model_path = MODEL_PATH if getattr(self.edition, 'enable_ai_organ', True) else ''
        self.ai_thread = AutoAIEngineThread(
            self.volume_hu,
            model_path=ai_model_path,
            spacing=spacing,
            callback=lambda mask, t, g=gen: self.on_auto_ai_finished(mask, t, g),
            progress_callback=lambda d, t, g=gen: self._on_ai_progress(d, t, g),
            failed_callback=lambda why, g=gen: self._on_ai_failed(why, g)
        )
        self.ai_thread.start()

    def _ai_stopped_text(self):
        return ("AI stopped to preserve manual mask edits" if self.is_english
                else "AI 已停止，保留当前手动蒙版编辑")

    def _stop_ai_for_manual_edit(self):
        """成功的手动编辑接管蒙版；也拦住已计算完但仍排在事件队列中的结果。"""
        if self._ai_state != 'running':
            return
        self._invalidate_running_ai()
        self._ai_state = 'stopped'
        self.lbl_ai_status.setStyleSheet("color: #8B949E; font-weight: bold;")
        self.lbl_ai_status.setText(self._ai_stopped_text())

    def _slice_spacing(self):
        """返回由 patient-space 相邻位置证明的 uniform slice spacing；否则 0。

        ``SliceThickness`` 是准直厚度，``SpacingBetweenSlices`` 也不能替代本次有序
        栈的实测几何。未知、重复或不规则位置必须保持 unavailable，不能填默认单位。
        """
        geometry = getattr(self, 'series_geometry', None)
        if geometry is None or not geometry.uniform_z_geometry_valid:
            return 0.0
        return float(geometry.slice_spacing_mm or 0.0)

    def _on_ai_progress(self, done, total, generation):
        """AI 滑窗推理进度回调（经 Qt 信号 QueuedConnection 投递到主线程）。仅更新当前代的进度显示。"""
        if generation != self._ai_generation or self._ai_state != 'running':
            return
        pct = int(100 * done / total) if total else 0
        self.lbl_ai_status.setText(
            f"AI Segmenting... {pct}%" if self.is_english else f"状态: AI 分割中... {pct}%")

    def _ai_done_text(self):
        """AI 完成后的状态文案：检出的器官类别数，以及是否发生过 spacing 重采样。

        重采样这件事必须让用户看见：它提高了结构级准确度（模型回到训练工况），
        但蒙版的边界是在 1.5mm 网格上决定的，映射回原分辨率后呈阶梯状——
        实测 0.713mm 数据上边界平台约 2 像素。用户在原图上看到锯齿边缘时，
        应当知道原因，而不是以为分割质量出了问题。
        """
        n = 0
        if self.volume_mask is not None:
            ids = np.unique(self.volume_mask)
            n = int(((ids != 0) & (ids != MANUAL_TRACK_LABEL)).sum())
        if getattr(self, '_ai_fallback', False):
            # 降级时【不】沿用「检出 N 个器官」：那句话与 25 类模型跑通时完全一样，
            # 而实际拿到的是连通域算法分出的双肺，既不分左右也不是模型输出。
            return (f"AI unavailable — classical fallback: lungs only, not model output "
                    f"({self._ai_time_ms:.0f}ms)" if self.is_english
                    else f"AI 不可用 — 已降级为经典算法：仅双肺，非模型输出 "
                         f"({self._ai_time_ms:.0f}ms)")
        txt = (f"Ready: {n} organs ({self._ai_time_ms:.0f}ms)" if self.is_english
               else f"状态: 检出 {n} 个器官 ({self._ai_time_ms:.0f}ms)")
        rs = getattr(self, '_ai_resampled', None)
        if rs:
            txt += (f" · resampled to {TARGET_SPACING}mm for inference; mask edges are "
                    f"quantised to that grid" if self.is_english
                    else f" · 推理前已重采样至 {TARGET_SPACING}mm，蒙版边界按该网格量化")
        return txt

    def _ai_failed_text(self):
        """AI 失败文案。措辞刻意区别于「检出 0 个器官」——后者意味着跑成功了但没找到，
        与彻底失败是两回事，混为一谈会误导用户以为这张影像里真的没有器官。"""
        return ("AI segmentation failed — see console; manual tools still available"
                if self.is_english else "状态: AI 分割失败 —— 详见控制台；手动工具仍可用")

    def _on_ai_failed(self, why, generation=None):
        """AI 推理彻底失败（含兜底路径）的回调，经 Qt 信号投递到主线程。

        不弹模态框：分割失败不阻断阅片，测量/标注/重建实验室都还能用，弹窗只会打断。
        故用醒目的红色状态文字 + 控制台详情。"""
        if getattr(self, '_leaving_document', False) or (getattr(self, '_active_source', None) is not None and self._active_source.source_binding is None):
            return
        if generation is not None and generation != self._ai_generation:
            return   # 过时的失败回调（用户已切到新数据），静默丢弃
        self._ai_state = 'failed'
        self.lbl_ai_status.setStyleSheet("color: #E74C3C; font-weight: bold;")
        self.lbl_ai_status.setText(self._ai_failed_text())

    def on_auto_ai_finished(self, final_mask, time_ms, generation=None):
        """AI 推理完成的回调（由 Qt 信号 QueuedConnection 投递到主线程执行）。

        投递机制勿改为 QTimer.singleShot：它依附调用它的子线程，而子线程无 Qt 事件循环，
        回调根本不 fire（本项目踩过此坑，AI 蒙版曾从未真正显示）。见 ai_engine._AISignals。

        generation 比对：防止旧数据的 AI 结果在新数据加载后才回调，覆盖新数据的蒙版。
        shape 比对：防止数组维度不匹配导致后续 volume_mask 操作越界。
        recon_mode_active 检查：若用户已切换到重建实验室，不触发 update_display，
          避免破坏正在展示的重建结果（V2/V3/V4 的弦图和重建图像）。
        """
        if getattr(self, '_leaving_document', False) or (getattr(self, '_active_source', None) is not None and self._active_source.source_binding is None):
            return
        if generation is not None and generation != self._ai_generation:
            return  # 过时的 AI 回调，静默丢弃
        if self.volume_hu is None or final_mask.shape != self.volume_hu.shape:
            return  # 数据已重置或维度不匹配，安全退出
        self._ai_state = 'done'
        self._ai_time_ms = time_ms
        self._mask_cache_clear_requested = False
        # 逐体素置信度由引擎作为实例属性带出（见 ai_engine.confidence 的说明）。
        # 形状不符或走了数学降级路径时置 None——定量表据此决定是否显示置信度列。
        self._ai_resampled = getattr(self.ai_thread, 'resampled_from', None)
        self._ai_fallback = bool(getattr(self.ai_thread, 'used_fallback', False))
        cf = getattr(self.ai_thread, 'confidence', None)
        cf = cf if (cf is not None and cf.shape == final_mask.shape) else None
        if self.study_document is not None:
            self._remember_active_series()
            doc, sid = self.study_document, self.active_series_uid
            record = doc.series[sid]
            version = doc.add_ai_result(sid, final_mask, cf, {
                'origin': 'runtime-ai', 'engine': type(self.ai_thread).__name__,
                'model_path': getattr(self.ai_thread, 'model_path', None),
                'model_sha256': None, 'elapsed_ms': float(time_ms),
                'fallback': self._ai_fallback,
            })
            working = record.layers['working-organs']
            preview = any(vd['view'].is_drawing for vd in self.views.values())
            has_edits = any(command.series_uid == sid for command in doc.history.commands)
            if working.provenance['origin'] == 'empty' and not working.mask.any() and not has_edits and not preview:
                doc.adopt_ai_result(sid, version, layer_id='working-organs')
                record.active_layer_id = 'working-organs'
            self.volume_mask, self.volume_conf = record.working_mask, record.confidence
            self._refresh_layer_controls()
        else:
            # 无文档的旧脚本/轻量夹具继续使用旧状态接口；真实载入不走此分支。
            self.volume_mask, self.volume_conf, self._mask_undo = final_mask, cf, []
        # 降级不是成功：绿色是「25 类模型跑通了」的语义，此处改用琥珀色，配合
        # _ai_done_text 里的文案，让「拿到的不是 AI 结果」在状态栏一眼可见。
        self.lbl_ai_status.setStyleSheet("color: #FFC107; font-weight: bold;" if self._ai_fallback
                                         else "color: #00FF00; font-weight: bold;")
        self.lbl_ai_status.setText(self._ai_done_text())
        self._update_organ_stats()
        if not self.recon_mode_active and not any(vd['view'].is_drawing for vd in self.views.values()):
            self.update_display()

    def closeEvent(self, event):
        """关窗收尾：取消仍在运行的后台 AI 推理，停止 Cine 定时器。
        动机：AI 单次推理约 8.8GB / ~100s，关窗若不取消，线程会继续占内存，且完成后
        经 Qt 信号回调到已拆除的窗口（对已删除的 QLabel setText）→ RuntimeError。"""
        if not self._prepare_document_leave():
            event.ignore()
            return
        if self.study_document is not None:
            self.study_document.on_change = None
        if self.ai_thread is not None:
            self.ai_thread.cancel()
        if hasattr(self, 'cancel_candidate_mask_worker'):
            self.cancel_candidate_mask_worker(wait=True)
        self._stop_cine()
        if getattr(self, '_help_center', None) is not None:
            self._closing_help_owner = True
            self._help_center.close()
        super().closeEvent(event)

    def on_slice_changed(self, idx):
        """切片滑动条 valueChanged 回调：更新 3D 光标 Z 轴坐标并刷新显示。
        无条件 update_display：临床/对比/重建三种模式各走自己的分支，确保切片滑条在
        重建实验室也能切换 V1 参考层（_render_recon_reference 靠 _recon_ref_z 判定是否重置流水线）。"""
        if self.current_3d_pos[0] != idx:
            self._cancel_view_interactions()
        self.current_3d_pos[0] = idx
        self.lbl_slice.setText(f"{'Slice: ' if self.is_english else '层数: '}{idx + 1} / {len(self.dicom_datasets)}")
        self.update_display()

    def update_display(self):
        """核心显示刷新函数：根据当前模式选择重建实验室分支或临床阅片分支。

        重建实验室模式：仅更新 V1（参考切片），并清空 / 禁用 V2-V4 重建流水线。
        临床阅片模式：对每个可见视图按平面切取 2D 截面、做窗宽窗位映射，
        叠加 AI 蒙版、渲染标注、更新 MPR 十字线。
        """
        self._refresh_workspace_state()
        if self.volume_hu is None:
            self.lbl_slice.setText('Slice: —' if self.is_english else '层数: —')
            self.lbl_ww.setText('WW: —'); self.lbl_wl.setText('WL: —')
            self._refresh_clear_target()
            return
        z, y, x = self.current_3d_pos

        if self.recon_mode_active:
            self._render_recon_reference(z)
            return

        if self.compare_mode_active and self.compare_volume is not None:
            self._render_compare()
            return

        ww_m, wl_m = self.slider_ww.value(), self.slider_wl.value()
        self.lbl_ww.setText(f"WW: {ww_m}"); self.lbl_wl.setText(f"WL: {wl_m}")
        ds = self.dicom_datasets[z]
        # 【行距与列距必须分开取】DICOM 的 PixelSpacing = [行间距, 列间距]，对应图像的
        # 垂直(Y)与水平(X)。此前全链路只取 idx=0 并把它同时当行距与列距用，面内各向
        # 异性时水平方向的 mm 换算、以及横断面的显示长宽比都会错。本项目现有数据
        # （RIDER 与 TotalSegmentator-Lite）面内恰好都是方形像素，所以这个错误在本地
        # 永远暴露不出来——与 _slice_spacing 里记下的那类坑同源。
        ps_row = self._dcm_float(ds, 'PixelSpacing', 1.0, idx=0)   # 行间距 → 垂直/Y
        ps_col = self._dcm_float(ds, 'PixelSpacing', ps_row, idx=1)  # 列间距 → 水平/X
        px_sp = ps_row      # 单值代表：仅用于层间距估算与四角叠加的 "Px" 一栏
        # 只有 uniform patient-space gaps 才是物理 z scale。viewer-only 的显示布局可以
        # 使用 1.0 像素比例，但 UI/测量不得把这个显示比例冒充成 mm。
        slice_thick = self._slice_spacing() or 1.0

        labels = set()
        named_objects = {}
        for vdata in self.views.values():
            if vdata['container'].isHidden():
                continue
            plane_labels, plane_objects = self._render_clinical_plane(
                vdata, z, y, x, ww_m, wl_m, px_sp, slice_thick,
                ps_row=ps_row, ps_col=ps_col)
            labels.update(plane_labels)
            for item in plane_objects:
                named_objects[item.layer_id] = item
        self._update_legend(sorted(labels), named_objects.values())
        self._refresh_clear_target()

    def _patient_display(self):
        """返回用于显示的 (ID, 姓名, 年龄)；脱敏模式下隐去真实身份（仅显示层，不改 DICOM）。"""
        if not self.dicom_datasets:
            return ("N/A", "N/A", "")
        if self.anonymize:
            return ("ANON", "Anonymized" if self.is_english else "已脱敏", "")
        ds = self.dicom_datasets[0]
        pid = str(getattr(ds, 'PatientID', 'N/A'))
        name = str(getattr(ds, 'PatientName', '') or 'N/A').replace('^', ' ')
        age = str(getattr(ds, 'PatientAge', '') or '')
        return (pid, name, age)

    def _refresh_patient_info(self):
        """按当前脱敏状态刷新右侧患者信息面板。"""
        pid, name, age = self._patient_display()
        self.info_labels["ID"].setText(pid)
        self.info_labels["NAME"].setText(name)
        self.info_labels["AGE"].setText(age if age else "N/A")

    def _toggle_anonymize(self, on):
        """切换脱敏：刷新患者面板与四角叠加（overlay 经 update_display 重建）。"""
        self.anonymize = on
        self._refresh_patient_info()
        if not self.recon_mode_active:
            self.update_display()

    @staticmethod
    def _dcm_float(ds, tag, default, idx=None):
        """安全读取 DICOM 数值标签为 float：标签缺失、为空(None)、非有限值(NaN/±Inf)、
        或无法转 float 时返回 default。idx 非空时取序列第 idx 个元素（如 PixelSpacing[0]）。

        动机一（None）：getattr 的默认值只在属性【缺失】时生效；畸形 DICOM 常把数值标签
        留空（pydicom 读回 None），此时 float(None) / None[idx] 会抛 TypeError，导致
        加载/显示/定量全线崩溃。

        动机二（NaN/Inf）：NaN 是【合法的 float】，上面的 None 检查与 float() 都拦不住它，
        会一路静默流到下游——这比崩溃更糟：
          · RescaleSlope=NaN → HU 全 NaN → 弦图 100% 非有限，而 BP/FBP/DFR 照常「跑通」
            出图，界面无任何异常提示，用户看到的是从垃圾数据算出来的图；
          · PixelSpacing=NaN → 所有距离/面积/体积测量静默变成 nan。
        实测确认过上述两条链路，故在此一并兜住：非有限值同样退回 default。"""
        v = getattr(ds, tag, None)
        if v is None:
            return default
        try:
            if idx is not None:
                v = v[idx]
            f = float(v)
        except (TypeError, ValueError, IndexError):
            return default
        return f if math.isfinite(f) else default

    @staticmethod
    def _safe_name(s, fallback="Unknown"):
        """把患者标识净化为安全文件名片段。患者 DICOM 数据不可信：PatientID/Name
        可能含 '/'、'\\' 或 '..'，若直接拼进路径会导致存盘失败（子目录不存在）甚至
        路径穿越写到导出目录之外。仅保留字母数字/中日韩等词字符与 . _ -，其余替换为 _，
        再去掉首尾点（杜绝 '..' 与隐藏文件），并限长避免 ENAMETOOLONG。
        存/取两侧都经此函数，同一 PatientID 恒定映射到同一文件名，保证往返一致。"""
        s = re.sub(r'[^\w.\-]', '_', str(s), flags=re.UNICODE).strip('. ')
        return (s[:64] or fallback)

    def _export_tag(self):
        """导出文件名用的患者标识；脱敏时返回匿名前缀，防止文件名泄露姓名。"""
        if self.anonymize or not self.dicom_datasets:
            nonce = self._anon_session_nonce or secrets.token_hex(6)
            self._anon_session_nonce = nonce
            return f"ANON-{nonce}"
        name = str(getattr(self.dicom_datasets[0], 'PatientName', 'P')).replace('^', '_')
        return self._safe_name(name, fallback="P")

    @staticmethod
    def _unique_export_path(directory, filename):
        """返回不会静默覆盖已有文件的安全路径（name, name_2, ...）。"""
        stem, ext = os.path.splitext(filename)
        candidate = os.path.join(directory, filename)
        n = 2
        while os.path.exists(candidate):
            candidate = os.path.join(directory, f"{stem}_{n}{ext}")
            n += 1
        return candidate

    def _toggle_overlay(self, on):
        """切换所有视图的 DICOM 信息叠加显隐。"""
        for vd in self.views.values():
            vd['view'].show_overlay = on
            vd['view'].viewport().update()

    def _apply_dicom_overlay(self, vdata, plane, z, y, x, ww, wl, px_sp, slice_thick,
                             ps_row=None, ps_col=None):
        """构建并下发 PACS 风格的四角信息叠加与解剖方位字母。"""
        e = self.is_english
        ds0 = self.dicom_datasets[0]
        Z_MAX, Y_MAX, X_MAX = self.volume_hu.shape
        idx, tot = {AXIAL: (z, Z_MAX), CORONAL: (y, Y_MAX), SAGITTAL: (x, X_MAX)}[plane]
        anatomical = vdata.get('patient_plane') is not None or self.canonical_orientation
        if anatomical:
            pname = ({AXIAL: "Axial", CORONAL: "Coronal", SAGITTAL: "Sagittal"} if e else
                     {AXIAL: "横断面", CORONAL: "冠状面", SAGITTAL: "矢状面"})[plane]
        else:
            pname = "Source voxel plane" if e else "原始体素平面"
        zoom = vdata['view'].transform().m11() * 100
        pid, pt_name, age = self._patient_display()   # 脱敏时隐去真实身份
        tl = [f"ID: {pid}", pt_name] + ([f"Age: {age}"] if age else [])
        z_text = (f"Z spacing {slice_thick:.2f}mm" if e else f"层间距 {slice_thick:.2f}mm") \
            if self.uniform_z_geometry_valid else ("Z spacing unavailable" if e else "层间距不可用")
        if self.inplane_spacing_valid:
            row = px_sp if ps_row is None else ps_row
            column = row if ps_col is None else ps_col
            px_text = (f"Px {row:.2f}mm" if np.isclose(row, column)
                       else f"Px {row:.2f}×{column:.2f}mm")
        else:
            px_text = "Px unavailable" if e else "像素间距不可用"
        corners = {
            'tl': tl,
            'tr': [f"{getattr(ds0, 'Modality', 'CT')}  ·  V{vdata['view'].view_id}", pname],
            'bl': [f"W: {int(ww)}  L: {int(wl)}", f"Zoom: {zoom:.0f}%"],
            'br': [f"{'Slice' if e else '层'} {idx + 1}/{tot}", z_text, px_text],
        }
        mapping = vdata.get('patient_plane')
        if mapping is not None and not self.canonical_orientation:
            lps = mapping.affine[:3, :3] @ np.array([x, y, z]) + mapping.affine[:3, 3]
            corners['br'][0] = 'LPS ' + ', '.join(f'{value:.1f}' for value in lps) + ' mm'
        if self._ct_preview_scale is not None and not self.hu_calibrated:
            corners['bl'].append("Preview · units unconfirmed" if e else "显示预览 · 单位未确认")
        # 解剖方位字母：Axial 图像左=解剖右(R)；冠/矢状面上=头(S)下=足(I)
        if vdata.get('display_projection'):
            corners['tr'].append(vdata['display_projection'] + (' · center-slice labels' if e else ' · 中心层标注'))
        if anatomical:
            orient = ({AXIAL: {'top': 'A', 'bottom': 'P', 'left': 'R', 'right': 'L'},
                       CORONAL: {'top': 'S', 'bottom': 'I', 'left': 'R', 'right': 'L'},
                       SAGITTAL: {'top': 'S', 'bottom': 'I', 'left': 'A', 'right': 'P'}}[plane])
        else:
            orient = {}
        vdata['view'].set_overlay(corners, orient)

    def _display_intensity(self, plane):
        """各显示入口共用预览变换；不改变原始体积或 HU 分析能力。"""
        if not self.hu_calibrated and self._ct_preview_scale is not None:
            slope, intercept = self._ct_preview_scale
            # float64 防止有效 DICOM 系数在 float32 中间乘法中先溢出。
            return plane.astype(np.float64) * slope + intercept
        return plane

    def _render_clinical_plane(self, vdata, z, y, x, ww_m, wl_m, px_sp, slice_thick,
                               ps_row=None, ps_col=None):
        """临床阅片分支：渲染单个视图的 2D 截面 + 蒙版 + 标注 + 十字线。"""
        plane = vdata['plane']
        source = self._active_source
        mapping = (mpr_geometry.patient_plane(source.affine, source.volume.shape, plane, (z, y, x))
                   if source is not None and source.affine is not None else None)
        vdata['patient_plane'] = mapping
        vdata['view'].measurement_unit = 'mm' if self.inplane_spacing_valid else 'px'
        pre = vdata['preset'].currentText()

        # 窗宽/窗位来源：优先使用各视图独立预设，否则跟随全局滑动条
        if not self._ct_windows_available() or pre in ["Global", "跟随"]:
            ww, wl = ww_m, wl_m
        else:
            ww, wl = self._WW_PRESETS.get(pre, ww_m), self._WL_PRESETS.get(pre, wl_m)

        # 根据平面切取对应的 2D 截面
        # 像素间距 sp=(行间距, 列间距)=(垂直/Y轴, 水平/X轴)，供 ruler 测距按真实 mm 换算
        # （graphics_view 里 d=√((dx·sp[1])²+(dy·sp[0])²)，故 sp[0] 配垂直、sp[1] 配水平）
        # 厚层投影：下拉为「单层」(index 0) 时走原路径，逐元素等价于直接切片；
        # 选到 MIP/MinIP/AIP 才按厚度取层块投影（projection.project 已保证 thickness=1 时一致）。
        pmode = ['slice', 'max', 'min', 'mean'][vdata['cb_proj'].currentIndex()]
        pthick = vdata['sp_thick'].value()
        idx_of = {AXIAL: z, CORONAL: y, SAGITTAL: x}
        resliced = mapping is not None and not self.canonical_orientation
        if resliced:
            hu = mapping.sample(self.volume_hu, fill=float(self.volume_hu.min()))
        elif pmode != 'slice' and pthick > 1:
            hu = projection.project(self.volume_hu, plane, idx_of[plane], pthick, pmode)
        elif plane == AXIAL:
            hu = self.volume_hu[z, :, :]
        elif plane == CORONAL:
            hu = self.volume_hu[:, y, :]     # (Z, X)：垂直=Z→SliceThickness，水平=X→PixelSpacing
        else:                                # SAGITTAL
            hu = self.volume_hu[:, :, x]     # (Z, Y)：垂直=Z→SliceThickness，水平=Y→PixelSpacing
        if plane != AXIAL and not resliced:
            # volume z 随 patient S 方向递增；显示需将 superior 放在 screen top，
            # 与 overlay 的上 S / 下 I 以及 hover/crosshair 坐标约定保持一致。
            hu = np.flipud(hu)
        # sp = (垂直/Y 的 mm 每像素, 水平/X 的 mm 每像素)，见 graphics_view 的卡尺换算。
        #   Axial    垂直=行→ps_row，水平=列→ps_col
        #   Coronal  垂直=Z→层间距，水平=X(列)→ps_col
        #   Sagittal 垂直=Z→层间距，水平=Y(行)→ps_row
        r = px_sp if ps_row is None else ps_row
        c = px_sp if ps_col is None else ps_col
        sp = (r, c) if plane == AXIAL else (slice_thick, c if plane == CORONAL else r)
        if mapping is not None:
            sp = mapping.spacing

        # 预览只变换这张显示切片（正向统一 affine 与投影可交换），避免另存整卷。
        vdata['display_projection'] = ({'max': 'MIP', 'min': 'MinIP', 'mean': 'AIP'}.get(pmode)
                                       if not resliced and pthick > 1 else None)
        vdata['annotation_intensity'] = hu
        hu = self._display_intensity(hu)
        # 窗宽窗位映射：显示强度 → [0, 255]；未知单位不得标为 HU。
        img = np.clip(hu, wl - ww / 2, wl + ww / 2)
        img = ((img - (wl - ww / 2)) / ww * 255).astype(np.uint8)
        if self.chk_invert.isChecked():
            img = 255 - img  # 反色（黑白反转），观察骨/软组织边界常用
        h, w = img.shape
        qimg = QImage(img.data, w, h, w, QImage.Format_Grayscale8).copy()

        # AI 多器官蒙版叠加：三个平面均支持。volume_mask 与 volume_hu 同形状(Z,H,W)，
        # 故按与上方 hu 完全相同的索引取对应平面的蒙版切片，保证叠加与影像逐像素对齐。
        # 用调色板 LUT 一步向量化上色，每个类别号映射到 constants.LABEL_LUT 的 RGBA（0=背景全透明）。
        mq = None
        present = ()
        visible_objects = []
        display_mask, objects = self._visible_object_masks()
        named_base = any(item.mask is display_mask for item in objects)
        if vdata['chk_anno'].isChecked() and display_mask is not None and not named_base:
            if resliced:
                sm = mapping.sample(display_mask, labels=True)
            elif plane == AXIAL:
                sm = display_mask[z, :, :]
            elif plane == CORONAL:
                sm = display_mask[:, y, :]
            else:                                  # SAGITTAL
                sm = display_mask[:, :, x]
            if plane != AXIAL and not resliced:
                sm = np.flipud(sm)
            present = np.unique(sm)
            present = present[present != 0]  # 剔除背景，得到本切片出现的器官类别
            if present.size:  # 性能优化：无器官时跳过 QImage 构建
                lut = LABEL_LUT
                if self._hidden_organs:
                    lut = LABEL_LUT.copy()
                    for lid in self._hidden_organs:
                        lut[lid] = 0  # 被隐藏器官置为全透明
                ov = np.ascontiguousarray(lut[sm])  # (h,w,4) RGBA
                mq = QImage(ov.data, w, h, w * 4, QImage.Format_RGBA8888).copy()
            # 图例统一在 update_display 末尾按全局状态刷新（此处不再各视图分别刷，避免多视图相互覆盖）

        if (vdata['chk_anno'].isChecked() and self.study_document is not None
                and self._display_layer_id is None):
            if objects:
                rgba = np.zeros((h, w, 4), np.uint8)
                if mq is not None:
                    rgba[:] = np.frombuffer(mq.constBits(), np.uint8).reshape(h, w, 4)
                for item in objects:
                    if resliced:
                        section = mapping.sample(item.mask, labels=True)
                    elif plane == AXIAL:
                        section = item.mask[z]
                    else:
                        section = np.flipud(item.mask[:, y, :] if plane == CORONAL else item.mask[:, :, x])
                    foreground = section != 0
                    if not foreground.any():
                        continue
                    visible_objects.append(item)
                    color = bytes.fromhex(item.color_hex[1:])
                    rgba[foreground] = (*color, 155)
                mq = QImage(rgba.data, w, h, w*4, QImage.Format_RGBA8888).copy()
        vdata['view'].set_image(QPixmap.fromImage(qimg), mq, sp)
        self._apply_dicom_overlay(vdata, plane, z, y, x, ww, wl, px_sp, slice_thick,
                                  ps_row=ps_row, ps_col=ps_col)
        vdata['view'].clear_annotations()  # 清除上一帧的标注图元，防止重影

        if vdata['chk_anno'].isChecked() and pmode == 'slice':
            self._render_annotations(vdata, z, sp)

        # MPR 十字准线：联动开启时各平面投影不同的坐标轴对
        if self.btn_mpr.isChecked():
            cx, cy = (mapping.voxel_to_scene((z, y, x))[:2] if mapping is not None else
                      mpr_geometry.voxel_to_crosshair(plane, z, y, x, self.volume_hu.shape))
            vdata['view'].draw_crosshair(cx, cy)
        else:
            vdata['view'].draw_crosshair(0, 0, show=False)
        return present, visible_objects

    def select_folder(self):
        """打开文件夹选择对话框，选择后触发 DICOM 加载。"""
        p = QFileDialog.getExistingDirectory(self, "Select Folder")
        if p:
            self.load_data(p)

    def load_demo_dicom(self):
        """加载随包附带的纯合成示例 DICOM 目录。"""
        demo_dir = app_paths.demo_dicom_dir()
        if demo_dir:
            self.load_data(demo_dir)
            return
        QMessageBox.information(
            self,
            "Demo CT Unavailable" if self.is_english else "未找到内置示例 CT",
            "Bundled synthetic demo_dicom directory was not found."
            if self.is_english else "未找到内置合成示例 DICOM 目录（demo_dicom）。",
        )

    # =========================================================================
    # 矩阵重建共用工具
    # =========================================================================
def build_arg_parser():
    import argparse

    parser = argparse.ArgumentParser(description="医学影像工作站 Pro + 重建")
    parser.add_argument("--data", metavar="DIR", default=None,
                        help="启动时加载的 DICOM 目录（显式指定时优先于最近工程恢复）")
    parser.add_argument("--no-restore", action="store_true",
                        help="启动时不自动恢复最近一次保存的工程")
    parser.add_argument("--edition", choices=("full", "pro-offline", "clinical-lite", "recon-lab"),
                        default=None, help="运行版本模式（默认读取 edition.json / MUI_EDITION / full）")
    parser.add_argument("--smoke-test", action="store_true",
                        help="运行非交互式启动与核心路径自检后退出（供打包验收）")
    parser.add_argument("--smoke-test-out", metavar="FILE", default=None,
                        help="将 --smoke-test 验收结果写为 JSON 文件")
    return parser


def run_smoke_test(window: MedicalViewer, out_path: str | None = None) -> int:
    """Run non-interactive startup & edition capability checks and return 0 on success."""
    import model_card
    import recon as recon_lib
    from constants import RECON_DL_MODEL

    ed = window.edition
    checks: dict[str, bool] = {}
    errors: list[str] = []

    def record(name: str, cond: bool, detail: str = "") -> None:
        ok = bool(cond)
        checks[name] = ok
        if not ok:
            errors.append(f"{name}: {detail}" if detail else name)

    try:
        card_zh = model_card.build_model_card(is_english=False)
        card_en = model_card.build_model_card(is_english=True)
        record("model_card", bool(card_zh and card_en))

        initial_lang = window.is_english
        window.toggle_language()
        window.toggle_language()
        record("i18n_roundtrip", window.is_english == initial_lang)

        demo_dir = app_paths.demo_dicom_dir()
        if ed.edition_id == "pro-offline":
            record("tabs_visible", window.tabs.isTabVisible(0) and window.tabs.isTabVisible(1))
            if demo_dir is not None:
                window.load_demo_dicom()
                record("demo_loaded", window.volume_hu is not None)
                window._invalidate_running_ai()
            if app_paths.is_frozen():
                record("organs_model_present", os.path.isfile(MODEL_PATH))
                record("organs_weights_present", os.path.isfile(MODEL_PATH + ".data"))
                has_dl_weights = os.path.isfile(RECON_DL_MODEL + ".data")
                record("dl_recon_consistent", recon_lib.dl_available(RECON_DL_MODEL) == has_dl_weights)
            phantom = recon_lib.simulation_phantom(64, 0)
            theta = np.linspace(0.0, 180.0, 60, endpoint=False)
            sino = recon_lib.compute_sinogram(phantom, theta)
            _, fbp = recon_lib.compute_fbp(sino, theta, "Ram-Lak")
            record("recon_smoke", fbp.shape == phantom.shape and bool(np.isfinite(fbp).all()))
        elif ed.edition_id == "clinical-lite":
            record("clinical_tab_only", window.tabs.isTabVisible(0) and not window.tabs.isTabVisible(1))
            record("reg_disabled", not window.btn_series_registration.isEnabled())
            record("ai_disabled", not ed.enable_ai_organ)
            if demo_dir is not None:
                window.load_demo_dicom()
                record("demo_loaded", window.volume_hu is not None)
                record("ai_fallback_path", window.ai_thread is not None and window.ai_thread.model_path == "")
                window._invalidate_running_ai()
        elif ed.edition_id == "recon-lab":
            record("recon_tab_only", not window.tabs.isTabVisible(0) and window.tabs.isTabVisible(1))
            record("recon_mode_active", bool(window.recon_mode_active and window._phantom_img is not None))
            window.generate_sinogram()
            window.run_fbp()
            record("recon_pipeline", window.current_sinogram is not None and window._last_recon_img is not None)
            if app_paths.is_frozen():
                has_dl_weights = os.path.isfile(RECON_DL_MODEL + ".data")
                record("dl_recon_consistent", recon_lib.dl_available(RECON_DL_MODEL) == has_dl_weights)
        else:
            record("tabs_visible", window.tabs.isTabVisible(0) and window.tabs.isTabVisible(1))
    except Exception as exc:
        record("exception", False, repr(exc))
    finally:
        window._invalidate_running_ai()
        window.close()

    all_ok = bool(checks) and all(checks.values()) and not errors
    payload = {
        "edition_id": ed.edition_id,
        "frozen": app_paths.is_frozen(),
        "portable": app_paths.is_portable_mode(),
        "user_data_root": str(app_paths.user_data_root()),
        "checks": checks,
        "errors": errors,
        "ok": all_ok,
    }
    if out_path:
        out_dir = os.path.dirname(os.path.abspath(out_path))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
    print(f"SMOKE {ed.edition_id}: ok={all_ok} checks={checks}")
    return 0 if all_ok else 1


def main(argv=None):
    """程序入口。可选 --data DIR 或 --no-restore；普通启动默认恢复最近一次已保存工程。"""
    import multiprocessing

    # freeze_support：多进程 'spawn' 模式在 macOS/Windows 打包环境中必须调用，
    # 防止子进程重入主程序逻辑导致无限递归启动
    multiprocessing.freeze_support()
    parser = build_arg_parser()
    args, qt_args = parser.parse_known_args(argv)
    app = QApplication(sys.argv[:1] + qt_args)
    window = MedicalViewer(
        data_dir=args.data,
        restore_recent=(args.data is None and not args.no_restore and not args.smoke_test),
        edition=args.edition,
    )
    if args.smoke_test:
        sys.exit(run_smoke_test(window, args.smoke_test_out))
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
