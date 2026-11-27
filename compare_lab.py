# =============================================================================
# 双序列随访对比 Mixin
# 负责：加载既往序列并排显示，按 ImagePositionPatient 解剖配准、切片/窗位联动。
#
# 设计：以 Mixin 形式并入 MedicalViewer（class MedicalViewer(QMainWindow,
#       ReconLabMixin, CompareMixin)）。方法通过 self 访问主窗口的 UI 控件与
#       状态（self.views / self.slider_* / self.compare_* / self.dicom_datasets
#       等）及留在 main.py 的共享方法（_read_dicom_dir / _dcm_float /
#       set_view_title / update_display）。
#       对比状态（compare_mode_active / compare_volume / compare_datasets /
#       _primary_zpos / _compare_zpos）在 MedicalViewer.__init__ 中初始化；
#       update_display 里对 compare_mode_active 的分派也留在 main。
# =============================================================================

from datetime import datetime

import numpy as np
from PySide6.QtCore import QSignalBlocker
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QFileDialog, QMessageBox

import followup
import mpr_geometry
import registration
import series_registration
from dicom_geometry import POSITION_ATOL_MM, analyze_series
from study_data import SeriesVolume, datasets_patient_identity, read_series_directory


class CompareMixin:
    """双序列随访对比相关方法集合，混入 MedicalViewer。"""

    def toggle_compare(self):
        """加载对比（既往）序列进入对比模式；已在对比模式则退出。"""
        if self.compare_mode_active:
            self._exit_compare_mode()
            return
        if (self.volume_hu is None or self.recon_mode_active
                or not all((getattr(self, 'hu_calibrated', False),
                            getattr(self, 'canonical_orientation', False),
                            getattr(self, 'inplane_spacing_valid', False),
                            getattr(self, 'uniform_z_geometry_valid', False)))):
            QMessageBox.information(self, "Info", "Load a primary series first (clinical mode)."
                                    if self.is_english else "请先在临床阅片模式加载主序列。")
            return
        path = QFileDialog.getExistingDirectory(
            self, "Select comparison series" if self.is_english else "选择对比序列目录")
        if not path:
            return
        self._compare_registration = None
        vol, dsets = self._read_compare_dir(path)
        if vol is None:
            QMessageBox.warning(self, "Failed", "Cannot read a DICOM series from that folder."
                                if self.is_english else "无法从该目录读取 DICOM 序列。")
            return
        self.compare_volume, self.compare_datasets = vol, dsets
        self._enter_compare_mode()

    @staticmethod
    def _unique_patient_identity(datasets):
        return datasets_patient_identity(datasets)

    def _compare_same_patient(self):
        primary = getattr(self, 'dicom_datasets', None) or ()
        prior = getattr(self, 'compare_datasets', None) or ()
        if not primary and not prior:
            return True
        if not primary or not prior:
            return False
        primary_ident = self._unique_patient_identity(primary)
        prior_ident = self._unique_patient_identity(prior)
        return primary_ident is not None and primary_ident == prior_ident

    def _compare_series_source(self, datasets, cache_attr):
        key = tuple(id(ds) for ds in datasets)
        cached = getattr(self, cache_attr, None)
        if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == key:
            return cached[1]
        active = getattr(self, '_active_source', None)
        if active is not None and tuple(getattr(active, 'datasets', ())) == tuple(datasets):
            source = active
        else:
            try:
                source = SeriesVolume.from_datasets(datasets)
            except (AttributeError, TypeError, ValueError):
                source = None
        setattr(self, cache_attr, (key, source))
        return source

    @staticmethod
    def _verified_registration_matrix(result, prior_src, primary_src):
        if isinstance(result, dict):
            try:
                result = series_registration.RegistrationResult.from_dict(result)
            except (KeyError, TypeError, ValueError):
                return None
        if not isinstance(result, series_registration.RegistrationResult):
            return None
        if (result.status not in ('reviewed', 'landmarks') or prior_src is None or primary_src is None
                or not prior_src.source_binding or not primary_src.source_binding):
            return None
        endpoints = {result.moving_sid: (result.moving_digest, result.moving_geometry),
                     result.fixed_sid: (result.fixed_digest, result.fixed_geometry)}
        if (endpoints.get(prior_src.series_uid) != (prior_src.source_binding['digest'], prior_src.geometry_binding)
                or endpoints.get(primary_src.series_uid) != (
                    primary_src.source_binding['digest'], primary_src.geometry_binding)):
            return None
        if result.status == 'landmarks':
            landmarks = result.quality.get('landmarks')
            if not isinstance(landmarks, dict):
                return None
            try:
                checked = series_registration.verify_landmarks(
                    result, landmarks['moving_lps'], landmarks['fixed_lps'],
                    tolerance_mm=landmarks['tolerance_mm'],
                )
            except (KeyError, TypeError, ValueError):
                return None
            if not np.allclose(landmarks.get('errors_mm', []), checked.quality['landmarks']['errors_mm']):
                return None
        elif result.status == 'reviewed':
            review = result.quality.get('review', {})
            if not isinstance(review, dict) or review.get('method') != 'visual':
                return None
            try:
                datetime.fromisoformat(review['reviewed_at'])
            except (KeyError, TypeError, ValueError):
                return None
        try:
            matrix = series_registration._rigid_matrix(result.moving_to_fixed_lps)
        except (TypeError, ValueError):
            return None
        return matrix if prior_src.series_uid == result.moving_sid else np.linalg.inv(matrix)

    def _compare_reference_transform(self):
        primary = getattr(self, 'dicom_datasets', None) or ()
        prior = getattr(self, 'compare_datasets', None) or ()
        if not primary and not prior:
            return True, None
        if not primary or not prior:
            return False, None
        primary_src = self._compare_series_source(primary, '_compare_primary_src_cache')
        prior_src = self._compare_series_source(prior, '_compare_prior_src_cache')
        explicit_reg = getattr(self, '_compare_registration', None)
        if explicit_reg is not None:
            mat = self._verified_registration_matrix(explicit_reg, prior_src, primary_src)
            return (mat is not None), mat
        doc = getattr(self, 'study_document', None)
        if doc is not None and primary_src is not None and prior_src is not None:
            pair = series_registration.registration_pair(prior_src.series_uid, primary_src.series_uid)
            rid = doc.registration_links.get(pair)
            if rid is not None and rid in doc.registrations:
                try:
                    result = series_registration.RegistrationResult.from_dict(doc.registrations[rid])
                    if result.status in ('reviewed', 'landmarks'):
                        mat = series_registration.result_matrix(
                            result, prior_src, primary_src, allow_candidate=False
                        )
                        return True, mat
                except (KeyError, TypeError, ValueError):
                    return False, None
        primary_for = followup.series_frame_of_reference_uid(primary)
        prior_for = followup.series_frame_of_reference_uid(prior)
        return (primary_for is not None and primary_for == prior_for), None

    @staticmethod
    def _transformed_zpos(prior_datasets, primary_datasets, prior_to_cur_lps):
        try:
            mat = series_registration._rigid_matrix(prior_to_cur_lps)
        except (TypeError, ValueError):
            return None
        if not primary_datasets or not prior_datasets:
            return None
        try:
            iop = np.asarray(primary_datasets[0].ImageOrientationPatient, dtype=float)
        except (AttributeError, TypeError, ValueError):
            return None
        if iop.shape != (6,) or not np.isfinite(iop).all():
            return None
        normal = np.cross(iop[:3], iop[3:])
        norm = float(np.linalg.norm(normal))
        if not np.isfinite(norm) or norm <= 1e-6:
            return None
        normal = normal / norm
        zs = []
        for ds in prior_datasets:
            try:
                ipp = np.asarray(ds.ImagePositionPatient, dtype=float)
            except (AttributeError, TypeError, ValueError):
                return None
            if ipp.shape != (3,) or not np.isfinite(ipp).all():
                return None
            transformed_ipp = mat[:3, :3] @ ipp + mat[:3, 3]
            zs.append(float(np.dot(transformed_ipp, normal)))
        arr = np.asarray(zs, dtype=float)
        return arr if arr.size and np.isfinite(arr).all() else None

    def _inplane_grid_aligned(self, z, z2, *, prior_to_cur_lps=None):
        primary = getattr(self, 'dicom_datasets', None) or ()
        prior = getattr(self, 'compare_datasets', None) or ()
        if not primary and not prior:
            return True
        if not primary or not prior:
            return False
        if not (0 <= z < len(primary) and 0 <= z2 < len(prior)):
            return False
        return followup.same_inplane_grid(
            primary[z], prior[z2], prior_to_cur_lps=prior_to_cur_lps
        )

    def _read_compare_dir(self, path):
        """读取独立 CT 候选，先按主序列患者与几何合约过滤，绝不选错患者或污染主文档。"""
        try:
            primary_datasets = getattr(self, 'dicom_datasets', None) or ()
            primary_ident = self._unique_patient_identity(primary_datasets)
            if primary_ident is None:
                return None, []
            candidate = read_series_directory(path)
            if not candidate.series:
                return None, []
            current_uid = str(getattr(primary_datasets[0], 'SeriesInstanceUID', '')).strip()
            eligible = [
                item for item in candidate.series
                if item.series_uid != current_uid and self._unique_patient_identity(item.datasets) == primary_ident
                and all((item.geometry.hu_calibrated, item.geometry.canonical_orientation,
                         item.geometry.inplane_spacing_valid, item.geometry.uniform_z_geometry_valid))
            ]
            if not eligible:
                return None, []
            cur_spacing = self._comparison_pixel_spacing(1)
            cur_shape = self.volume_hu.shape[1:] if getattr(self, 'volume_hu', None) is not None else None

            def _rank(item):
                prior_ds = item.datasets[0]
                prior_spacing = tuple(self._dcm_float(prior_ds, 'PixelSpacing', 1.0, idx=i) for i in (0, 1))
                spacing_match = followup.same_pixel_spacing(cur_spacing, prior_spacing)
                inplane_match = followup.same_inplane_grid(primary_datasets[0], prior_ds)
                same_for = followup.same_frame_of_reference(primary_datasets[0], prior_ds)
                shape_match = cur_shape is not None and item.volume.shape[1:] == cur_shape
                return (spacing_match and inplane_match and shape_match,
                        same_for, spacing_match, inplane_match, len(item.datasets))

            source = max(eligible, key=_rank)
            self._compare_prior_src_cache = (tuple(id(ds) for ds in source.datasets), source)
            return source.volume, list(source.datasets)
        except Exception as e:
            print(f"读取对比序列失败: {e}")
            return None, []

    @staticmethod
    def _zpos_array(datasets, reference=None):
        """取各切片沿 slice normal 的 patient-space 投影；无法证明则返回 None。

        【NaN 必须和缺失同等对待】patient-space 投影由完整有限 IPP 与逐片合规 IOP
        共同证明；任一向量畸形都不能流入 nearest_slice 的 np.argmin，否则可能让多个
        主序列层映射到同一既往切片，而界面仍显示已配准，差值/RMSE 就会基于错误配对。
        返回 None 会让调用方回退到按索引比例配准，那是可见且可解释的降级。
        """
        geometry = analyze_series(datasets)
        if geometry.projected_positions_mm is None:
            return None
        return CompareMixin._transformed_zpos(datasets, datasets if reference is None else reference, np.eye(4))

    def _enter_compare_mode(self):
        """进入独立对比视图；临床观察位置与布局只在有效来源下恢复。"""
        self._cancel_view_interactions()
        self._pre_compare_layout = self.combo_layout.currentIndex()
        self._compare_clinical_snapshot = {
            'source': (self.volume_hu, self.active_series_uid),
            'mpr': self.btn_mpr.isChecked(),
            'sizes': {name: getattr(self, name).sizes()
                      for name in ('main_splitter', 'top_splitter', 'bottom_splitter')},
            'cameras': {vid: (vd['plane'], self._capture_view_camera(vd['view']))
                        for vid, vd in self.views.items()},
            'rects': {vid: vd['view'].scene.sceneRect() for vid, vd in self.views.items()},
        }
        updates_enabled = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        try:
            self.compare_mode_active = True
            self._primary_zpos = self._zpos_array(self.dicom_datasets)
            self._compare_zpos = self._zpos_array(self.compare_datasets, self.dicom_datasets)
            # MPR 回调会重排默认平面；模式切换仅临时收起联动，不能改临床选择。
            with QSignalBlocker(self.btn_mpr), QSignalBlocker(self.combo_layout):
                self.btn_mpr.setChecked(False)
                self.combo_layout.setCurrentIndex(1)
            for vd in self.views.values():
                view = vd['view']
                view.draw_crosshair(0, 0, show=False)
                view.set_image(QPixmap())
                view.set_overlay({}, {})
                view.clear_annotations()
                view.resetTransform()
                view._user_zoomed = False
            self._apply_grid_visibility(1)
            self._apply_grid_sizes(1)
            self.btn_compare.setText("Exit Compare" if self.is_english else "退出对比")
            self.chk_register.setEnabled(True)
            self._sync_view_controls()
            self.update_display()
            self.centralWidget().layout().activate()
            for vd in self.views.values():
                if not vd['container'].isHidden():
                    vd['container'].layout().activate()
                    vd['view'].fit_if_idle()
        finally:
            self.setUpdatesEnabled(updates_enabled)

    def _exit_compare_mode(self):
        """退出对比模式：释放对比序列、还原布局与按钮。"""
        self._cancel_view_interactions()
        saved = getattr(self, '_compare_clinical_snapshot', None)
        same_source = saved is not None and self._same_view_source(
            saved['source'], (self.volume_hu, self.active_series_uid))
        updates_enabled = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        try:
            self.compare_mode_active = False
            self.compare_volume = None
            self.compare_datasets = []
            self._compare_registration = None
            self._compare_primary_src_cache = None
            self._compare_prior_src_cache = None
            self._primary_zpos = self._compare_zpos = None
            self.btn_compare.setText("Load Comparison" if self.is_english else "加载对比序列")
            # 配准偏好保留；临床 MPR 则仅对原来源恢复，且不触发默认平面重排。
            self.chk_register.setEnabled(False)
            with QSignalBlocker(self.btn_mpr), QSignalBlocker(self.combo_layout):
                self.btn_mpr.setChecked(bool(same_source and saved['mpr']))
                self.combo_layout.setCurrentIndex(self._pre_compare_layout)
            for vid, vd in self.views.items():
                view = vd['view']
                view.set_image(QPixmap())
                view.set_overlay({}, {})
                view.clear_annotations()
                view.draw_crosshair(0, 0, show=False)
                view.resetTransform()
                view._user_zoomed = False
                self.set_view_title(vid, f"V{vid}")
            self._apply_grid_visibility(self._pre_compare_layout)
            if same_source:
                for name, sizes in saved['sizes'].items():
                    getattr(self, name).setSizes(sizes)
            else:
                self._apply_grid_sizes(self._pre_compare_layout)
            self._sync_view_controls()
            self.update_display()
            if same_source:
                # 隐藏窗尚未补画；先恢复其场景范围，避免空图把原中心夹到原点。
                for vid, vd in self.views.items():
                    if vd['container'].isHidden():
                        vd['view'].scene.setSceneRect(saved['rects'][vid])
                self._restore_mode_cameras(saved['cameras'], clinical=True)
        finally:
            self._compare_clinical_snapshot = None
            self.setUpdatesEnabled(updates_enabled)

    def _render_compare(self):
        """对比模式渲染：V1=当前序列，V2=既往序列（按比例映射切片），共享窗位。"""
        z = self.current_3d_pos[0]
        ww, wl = self.slider_ww.value(), self.slider_wl.value()
        self.lbl_ww.setText(f"WW: {ww}"); self.lbl_wl.setText(f"WL: {wl}")
        Z1 = self.volume_hu.shape[0]
        self._show_windowed(1, self.volume_hu[z], ww, wl, slice_index=z)
        self.set_view_title(1, f"V1 [Current {z + 1}/{Z1}]" if self.is_english else f"V1 [当前 {z + 1}/{Z1}]")
        Z2 = self.compare_volume.shape[0]
        ref_ok, prior_to_cur_lps = self._compare_reference_transform()
        compare_zpos = self._compare_zpos
        if prior_to_cur_lps is not None and compare_zpos is not None:
            transformed = self._transformed_zpos(
                getattr(self, 'compare_datasets', None) or (),
                getattr(self, 'dicom_datasets', None) or (),
                prior_to_cur_lps,
            )
            compare_zpos = transformed if transformed is not None and len(transformed) == Z2 else None
        # 优先按解剖 z 坐标配准（同一解剖层面），缺位置信息才回退到索引比例
        if self._primary_zpos is not None and compare_zpos is not None and len(self._primary_zpos) > z:
            z2 = mpr_geometry.nearest_slice(compare_zpos, self._primary_zpos[z])
            reg = "配准" if not self.is_english else "reg"
        else:
            z2 = min(Z2 - 1, max(0, int(round(z / max(1, Z1 - 1) * (Z2 - 1)))))
            reg = "比例" if not self.is_english else "ratio"
        prior = self.compare_volume[z2]
        cur_spacing = self._comparison_pixel_spacing(1, z)
        prior_spacing = self._comparison_pixel_spacing(2, z2)
        grid_ok, grid_reason = followup.can_compare(self.volume_hu[z], prior)
        has_planes = self._primary_zpos is not None and compare_zpos is not None
        same_plane = has_planes and abs(compare_zpos[z2] - self._primary_zpos[z]) <= POSITION_ATOL_MM
        has_dicom = bool(getattr(self, 'dicom_datasets', None) or self.compare_datasets)
        same_grid = not has_dicom
        if same_plane and has_dicom:
            primary_datasets = getattr(self, 'dicom_datasets', None) or ()
            if z < len(primary_datasets) and z2 < len(self.compare_datasets):
                same_plane, same_grid = followup.slice_grid_alignment(
                    primary_datasets[z], self.compare_datasets[z2], prior.shape, prior_to_cur_lps=prior_to_cur_lps)
            else:
                same_plane = False
        if not ref_ok:
            reg = 'unregistered' if self.is_english else '未配准'
        elif has_planes and not same_plane:
            reg = 'nearest slice' if self.is_english else '最近切片，非同层'
        if not self._compare_same_patient():
            grid_reason = "patient identity differs" if self.is_english else "患者身份不一致"
        elif not ref_ok:
            grid_reason = "frame of reference differs or missing" if self.is_english else "空间参照系不同或缺失"
        elif grid_ok and not followup.same_pixel_spacing(cur_spacing, prior_spacing):
            grid_reason = ("pixel spacing differs; resampling required" if self.is_english
                           else "像素间距不同，需先重采样")
        elif (has_dicom or has_planes) and not same_plane:
            grid_reason = 'slice planes do not coincide' if self.is_english else '无法确认两张切片位于同一层面'
        elif grid_ok and (not same_grid or not self._inplane_grid_aligned(z, z2, prior_to_cur_lps=prior_to_cur_lps)):
            grid_reason = "in-plane grids differ" if self.is_english else "平面内像素网格不同"
        # 像素空间旋转只有方形像素才是物理刚性旋转；非方形像素先限制为平移。
        translation_only = not np.isclose(cur_spacing[0], cur_spacing[1], rtol=1e-3, atol=1e-4)
        rtag = ''
        # 平面内刚性配准：勾选后先把既往层对齐到当前层，再显示与算差异。
        # 只在同尺寸时尝试；registration 内部带安全阀，NCC 不升则不采用（applied=False），
        # 此时 rtag 明确标出"未采用"，避免用户以为已配准。
        applied_reg = False       # 真实采用状态，供 _compare_stat_text 如实标注
        if getattr(self, 'chk_register', None) is not None and self.chk_register.isChecked():
            if not grid_reason:
                r = registration.register_rigid(self.volume_hu[z], prior,
                                                **({'max_angle': 0} if translation_only else {}))
                if r['applied']:
                    applied_reg = True
                    prior = registration.apply_rigid(prior, r['angle_deg'], r['shift_yx'])
                    dy, dx = r['shift_yx']
                    rtag = (f" · reg {r['angle_deg']:+.1f}° ({dy:+d},{dx:+d}) NCC {r['ncc_before']:.2f}→{r['ncc_after']:.2f}"
                            if self.is_english else
                            f" · 配准 {r['angle_deg']:+.1f}° ({dy:+d},{dx:+d}) NCC {r['ncc_before']:.2f}→{r['ncc_after']:.2f}")
                else:
                    rtag = " · reg not applied" if self.is_english else " · 配准未采用"
                if translation_only:
                    rtag += " · translation only (non-square pixels)" if self.is_english else " · 仅平移（非方形像素）"
            else:
                rtag = f" · reg n/a ({grid_reason})" if self.is_english else f" · 配准不适用（{grid_reason}）"
        self._show_windowed(2, prior, ww, wl, slice_index=z2)
        # 标题带既往检查日期（脱敏时隐去——检查日期属可识别信息）
        date = '' if self.anonymize else (str(getattr(self.compare_datasets[0], 'StudyDate', '')) if self.compare_datasets else '')
        dtag = f" {date[:4]}-{date[4:6]}-{date[6:8]}" if len(date) == 8 else ''
        stat = self._compare_stat_text(self.volume_hu[z], prior, applied_reg, grid_reason)
        self.set_view_title(2, (f"V2 [Prior{dtag} {z2 + 1}/{Z2} · {reg}]{rtag}{stat}" if self.is_english
                                else f"V2 [既往{dtag} {z2 + 1}/{Z2} · {reg}]{rtag}{stat}"))
        # 【V4 必须清空】对比模式只用到 V1/V2（V3 是差值图，由 _compare_stat_text 在可见时
        # 渲染）。V4 没有任何分支写它——对比模式默认强制 1×2，V4 隐藏所以看不出来；可一旦
        # 用户手动切回 2×2，V4 就挂着【进入对比之前】的那张临床图，标题也停在旧文本。
        # 画面上于是出现「三个对比视图 + 一个主序列的陈旧 MPR」，且毫无提示。
        v4 = self.views.get(4)
        if v4 is not None and not v4['container'].isHidden():
            v4['view'].set_image(QPixmap())      # 空图：宁可留白，也不显示会被误读的旧画面
            v4['view'].set_overlay({}, {})
            v4['view'].clear_annotations()
            self.set_view_title(4, "V4 [unused in comparison mode]" if self.is_english
                                else "V4 [对比模式下未使用]")

    def _compare_stat_text(self, cur, prev, applied_reg=False, unavailable_reason=''):
        """本层 HU 差异定量，返回可直接拼进 V2 标题的一段文字（无差异可比时返回提示）。

        计算全在无 Qt 的 followup 模块，本方法只做取值与格式化。
        差值图另在 V3 渲染——但对比模式默认是 1×2 双窗，V3 处于隐藏状态，
        故仅当用户切到四窗（V3 可见）时才渲染，避免为看不见的视图做无用计算。

        【勿夸大】未勾选「配准」时只做了 z 轴层面对齐，平面内未校正，差值中混有体位
        与呼吸相位差异；勾选后已做平面内刚性配准（平移+旋转），但仍无形变配准，
        呼吸导致的器官形变不会被校正。两种情况都只宜作定性参考，不是临床意义上的
        病灶变化量——故标题按当前状态如实标注是哪一种。
        """
        e = self.is_english
        # 【判据是「实际采用了吗」，不是「勾选了吗」】registration 内部有安全阀：
        # NCC 不升则 applied=False，此时 prev 是**未配准**的原图。若这里仍按 checkbox
        # 判定，标题会同时出现「配准未采用」与「已刚性配准，无形变校正」——两句直接
        # 矛盾，而后者会让读者以为差值里的体位差已被校正。故由调用方传入真实采用状态。
        registered = bool(applied_reg)
        scope = ("rigid-aligned, no deformable" if registered else "z-aligned only") if e else \
                ("已刚性配准，无形变校正" if registered else "仅z轴对齐")
        ok, why = followup.can_compare(cur, prev)
        if not ok or unavailable_reason:
            why = unavailable_reason or why
            if 3 in self.views:
                v3 = self.views[3]['view']
                v3.set_image(QPixmap()); v3.set_overlay({}, {}); v3.clear_annotations()
                self.set_view_title(3, "V3 [Difference unavailable]" if e else "V3 [差值不可用]")
            return f" · Δ n/a ({why})" if e else f" · Δ 不可比（{why}）"
        s = followup.compare_slices(cur, prev)
        # 差值图叠加到 V3——仅在它确实可见时才做（默认双窗布局下 V3 隐藏）
        if 3 in self.views and not self.views[3]['container'].isHidden():
            d = followup.diff_map(cur, prev)
            self._show_windowed(3, cur, self.slider_ww.value(), self.slider_wl.value(), slice_index=self.current_3d_pos[0])
            rgba = np.ascontiguousarray(followup.diff_to_rgba(d))
            h, w = d.shape
            mq = QImage(rgba.data, w, h, w * 4, QImage.Format_RGBA8888).copy()
            v3 = self.views[3]['view']
            v3.set_image(v3.image_item.pixmap(), mq)
            self.set_view_title(3, "V3 [Difference map · warm = denser now]" if e
                                else "V3 [差值图 · 暖色=当前更致密]")
        return (f" · Δ{s['mean_diff']:+.0f} MAE {s['mae']:.0f} RMSE {s['rmse']:.0f} HU ({scope})" if e
                else f" · Δ{s['mean_diff']:+.0f} 绝对差 {s['mae']:.0f} RMSE {s['rmse']:.0f} HU（{scope}）")

    def _comparison_pixel_spacing(self, vid, slice_index=0):
        datasets = self.compare_datasets if vid == 2 else self.dicom_datasets
        ds = datasets[slice_index] if datasets and 0 <= slice_index < len(datasets) else None
        # 没有 DICOM 的独立数值图按像素显示；真实对比入口已验证两份序列几何。
        return tuple(self._dcm_float(ds, 'PixelSpacing', 1.0, idx=i) for i in (0, 1))

    def _show_windowed(self, vid, hu2d, ww, wl, *, slice_index=0):
        """把 2D HU 切片按窗位映射为灰度显示到指定视图（对比模式用，不叠加蒙版/标注/四角信息）。"""
        img = np.clip(hu2d, wl - ww / 2, wl + ww / 2)
        img = ((img - (wl - ww / 2)) / ww * 255).astype(np.uint8)
        if self.chk_invert.isChecked():
            img = 255 - img
        img = np.ascontiguousarray(img)
        h, w = img.shape
        qimg = QImage(img.data, w, h, w, QImage.Format_Grayscale8).copy()
        v = self.views[vid]['view']
        v.set_image(QPixmap.fromImage(qimg), pixel_spacing=self._comparison_pixel_spacing(vid, slice_index))
        v.set_overlay({}, {})
        v.clear_annotations()
