"""Standalone contracts also called by the unified GUI regression entry point."""

import os
import sys

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

def test_sampling_density(check):
    print("[重建采样密度]")
    import recon
    th = recon.make_theta(180, 180 * 4)
    check(len(th) == 720 and th[-1] < 180, "180° 4× 过采样 = 720 投影且覆盖不变")


def test_patient_space_geometry_contract(check):
    """纯函数验证 LPS affine、normal 排序、容差边界与 uniform-z fail-closed。"""
    print("[DICOM geometry：LPS affine / tolerance / z contract]")
    from types import SimpleNamespace

    import dicom_geometry as dg

    axial = (1, 0, 0, 0, 1, 0)

    def ds(z, iop=axial, ipp=True, slope=1, intercept=-1024):
        kw = dict(ImageOrientationPatient=iop, PixelSpacing=(2, 3),
                  RescaleSlope=slope, RescaleIntercept=intercept,
                  ImageType=('ORIGINAL', 'PRIMARY', 'AXIAL'))
        if ipp:
            kw['ImagePositionPatient'] = (0, 0, z)
        return SimpleNamespace(**kw)

    # 【几何字段的 NaN 拒绝】NaN 是本项目记在案的已知踩坑：它是合法 float，`is None`
    # 与 float() 都拦不住。_dcm_float 那一侧早有覆盖，但 dicom_geometry 里 IPP / IOP /
    # PixelSpacing 的 non-finite 拒绝此前从未被任何断言触发——把 _finite_vector 里的
    # np.all(np.isfinite(...)) 整条删掉，全套仍绿。以下三条各自钉住一个字段。
    nan = float('nan')
    g_iop = dg.analyze_series([ds(0, iop=(1, 0, 0, 0, nan, 0)), ds(2, iop=(1, 0, 0, 0, nan, 0))])
    check(not g_iop.canonical_orientation and g_iop.sort_indices is None,
          "IOP 含 NaN → 方向不可证且不给排序（non-finite 拒绝生效）")
    g_ipp = dg.analyze_series([SimpleNamespace(ImageOrientationPatient=axial,
                                               PixelSpacing=(2, 3), RescaleSlope=1,
                                               RescaleIntercept=-1024,
                                               ImageType=('ORIGINAL', 'PRIMARY', 'AXIAL'),
                                               ImagePositionPatient=(0, 0, nan)),
                               ds(2)])
    check(not g_ipp.uniform_z_geometry_valid and g_ipp.slice_spacing_mm is None,
          "IPP 含 NaN → z 几何不可证，不产出伪层距")
    g_ps = dg.analyze_series([SimpleNamespace(ImageOrientationPatient=axial,
                                              PixelSpacing=(nan, 3), RescaleSlope=1,
                                              RescaleIntercept=-1024,
                                              ImageType=('ORIGINAL', 'PRIMARY', 'AXIAL'),
                                              ImagePositionPatient=(0, 0, 0)),
                              ds(2)])
    check(not g_ps.inplane_spacing_valid,
          "PixelSpacing 含 NaN → 面内间距不可证，不开放 mm 换算")
    # 【上面三条钉的是结果，杀不掉守卫本身】NaN 参与的比较天然为 False，所以即使把
    # _finite_vector 里的 isfinite 整条删掉，三个 contract 依旧都是 False、断言照样通过
    # ——实测确认。真正要钉的是「非有限值一律退成 None」这个契约，故直接测该函数。
    for bad, why in ((float('nan'), 'NaN'), (float('inf'), '+Inf'), (float('-inf'), '-Inf')):
        probe = SimpleNamespace(ImagePositionPatient=(0.0, bad, 2.0),
                                ImageOrientationPatient=axial, PixelSpacing=(bad, 3.0))
        check(dg._finite_vector(probe, 'ImagePositionPatient', 3) is None
              and dg._finite_vector(probe, 'PixelSpacing', 2) is None,
              f"_finite_vector 对含 {why} 的向量退回 None（非有限值不得流入几何计算）")
    ok_probe = SimpleNamespace(ImagePositionPatient=(0.0, 1.0, 2.0))
    check(dg._finite_vector(ok_probe, 'ImagePositionPatient', 3) is not None,
          "_finite_vector 对全有限向量正常返回（上面三条不是靠恒 None 通过的）")

    reversed_series = [ds(4, slope=2), ds(0, intercept=-1000), ds(2, slope=3)]
    g = dg.analyze_series(reversed_series)
    check(g.sort_indices == (1, 2, 0) and g.slice_spacing_mm == 2.0,
          f"按 dot(IPP, normal) 统一排序并推导 2mm gap（得 {g.sort_indices}/{g.slice_spacing_mm}）")
    check(g.hu_calibrated and g.canonical_orientation and g.inplane_spacing_valid
          and g.uniform_z_geometry_valid,
          "逐片不同 slope/intercept 合法，四项能力独立为 True")

    eps_in = dg.CANONICAL_ORIENTATION_ATOL * 0.5
    eps_out = dg.CANONICAL_ORIENTATION_ATOL * 2.0
    inside = (1, eps_in, 0, -eps_in, 1, 0)
    outside = (1, eps_out, 0, -eps_out, 1, 0)
    check(dg.analyze_series([ds(0, inside), ds(1, inside)]).canonical_orientation,
          "IOP perturbation 在命名 tolerance 内视为 canonical")
    check(not dg.analyze_series([ds(0, outside), ds(1, outside)]).canonical_orientation,
          "IOP perturbation 越过 tolerance 后不再伪称 canonical")

    inconsistent = dg.analyze_series([ds(0), ds(1), ds(2, (0, 1, 0, 0, 0, 1))])
    duplicate = dg.analyze_series([ds(0), ds(1), ds(1)])
    irregular = dg.analyze_series([ds(0), ds(1), ds(3)])
    missing = dg.analyze_series([ds(0), ds(1, ipp=False)])
    drifted = [ds(0), ds(1), ds(2)]
    for i, item in enumerate(drifted):
        item.ImagePositionPatient = (i * 0.25, 0, i)
    jittered = [ds(0), ds(1), ds(2)]
    for i, item in enumerate(jittered):
        item.ImagePositionPatient = (i * dg.POSITION_ATOL_MM * 0.25, 0, i)
    check(not inconsistent.uniform_z_geometry_valid and not inconsistent.canonical_orientation,
          "slice IOP 不一致关闭 canonical 与 uniform-z")

    # 第二片的 column direction 只偏 5e-5，仍落在 series consistency tolerance 内；
    # 若只验证首片的 norm/dot，它会被错误接受，故必须逐片先验正交性。
    later_nonorthogonal = (1, 0, 0, 5e-5, 1, 0)
    per_slice_bad = dg.analyze_series([ds(0), ds(1, later_nonorthogonal)])
    check(not per_slice_bad.canonical_orientation
          and not per_slice_bad.uniform_z_geometry_valid,
          "首片合法、后片轻微非正交：逐片 IOP 校验 fail closed")
    check(not duplicate.uniform_z_geometry_valid and not irregular.uniform_z_geometry_valid
          and not missing.uniform_z_geometry_valid,
          "重复、不规则或缺失位置均关闭 uniform-z")
    check(not dg.analyze_series(drifted).uniform_z_geometry_valid
          and dg.analyze_series(jittered).uniform_z_geometry_valid,
          "slice origin 面内漂移 fail closed，容差内数值 jitter 不误伤")

    patient_coordinate = getattr(dg, 'patient_coordinate', None)
    edge_labels = getattr(dg, 'voxel_plane_edge_labels', None)
    check(callable(patient_coordinate) and callable(edge_labels),
          "产品 geometry 模块公开 DICOM array→patient LPS 与 edge derivation")
    if callable(patient_coordinate) and callable(edge_labels):
        # 不对称 landmark 位于 array(r=9,c=7)：3mm column direction、2mm row direction。
        point = patient_coordinate((-10, -20, 30), axial, (2, 3), row=9, column=7)
        check(np.allclose(point, (11, -2, 30)),
              f"不对称 landmark 的实际 LPS=(11,-2,30)，即向 Left/Posterior 移动（得 {point}）")
        check(edge_labels(axial) == {'top': 'A', 'bottom': 'P', 'left': 'R', 'right': 'L'},
              "由真实 LPS edge 推导 canonical axial 上A/下P/左R/右L")


def test_raw_display_window_limits(check):
    """灰度适配只使用有效存储值，padding / 常量 / 非有限数据不会造假单位。"""
    from windowing import raw_display_window

    print("[raw 窗位纯函数：padding、常量与非有限值]")
    volume = np.array([[[-2000, -1999, 0, 2048, 4095]]], dtype=np.float32)
    before = volume.copy()
    w, level, low, high, maximum = raw_display_window(volume, [(-2000, -1999)])
    check(w == 4095 and level == 2048 and high >= 4095 and maximum >= w,
          "padding range 排除后显示 0..4095；中灰≈2048 而非 HU -500")
    check(np.array_equal(volume, before), "窗位计算不修改输入数组")
    check(raw_display_window(np.full((1, 2, 2), 100))[:2] == (1, 100),
          "常量存储值居中且 WW 非零")
    check(raw_display_window(np.array([[[np.nan, np.inf]]]))[:2] == (1, 0),
          "没有有限值时可确定回退，不产生 NaN 窗位")
    check(raw_display_window(volume[:, :, :2], [(-2000, -1999)])[:2] == (1, 0),
          "全 padding 卷使用无单位安全显示窗口")


def test_ct_preview_rescale_contract(check):
    """缺单位可预览不等于一切都能套 CT 窗；纯 helper 无 Qt / 数据依赖。"""
    from copy import deepcopy
    from types import SimpleNamespace

    from dicom_geometry import analyze_series, ct_preview_rescale

    print("[窗预览：独立显示变换合约与拒绝路径]")
    source = SimpleNamespace(Modality='CT', SOPClassUID='1.2.840.10008.5.1.4.1.1.2',
                             ImageType=['DERIVED', 'SECONDARY', 'PROCESSED'],
                             RescaleSlope=1, RescaleIntercept=-1024)
    check(ct_preview_rescale([source, source]) == (1, -1024)
          and not analyze_series([source, source]).hu_calibrated,
          "可显示的统一 affine 不构成 HU 证明")
    check(ct_preview_rescale([]) is None, "空序列无显示变换")
    for field, value in (
            ('RescaleType', 'ED'), ('RescaleType', 'HU_MOD'),
            ('RescaleSlope', 0), ('RescaleSlope', -1), ('RescaleSlope', float('nan')),
            ('RescaleSlope', 2), ('RescaleIntercept', None), ('RescaleIntercept', float('inf')),
            ('RescaleIntercept', -1000), ('Modality', 'MR'),
            ('SOPClassUID', '1.2.840.10008.5.1.4.1.1.2.1'),
            ('MultienergyCTAcquisition', 'YES'), ('ModalityLUTSequence', []),
            ('ImageType', ['ORIGINAL', 'PRIMARY', 'LOCALIZER']), ('ImageType', None)):
        altered = deepcopy(source); setattr(altered, field, value)
        check(ct_preview_rescale([source, altered]) is None,
              f"整卷拒绝单层不支持 / 混合值 {field}={value}")
    declared = deepcopy(source); declared.RescaleType = 'HU'
    check(ct_preview_rescale([declared]) is None, "已有 HU 证据不再重复显示变换")


def _recon_disk(n, radius_frac=0.3, val=1.0):
    """半径 = radius_frac·n 的均匀圆盘，圆心取几何中心 (n-1)/2（与 radon 的探测器中心对齐）。"""
    c = (n - 1) / 2.0
    Y, X = np.ogrid[:n, :n]
    return (((Y - c) ** 2 + (X - c) ** 2 <= (radius_frac * n) ** 2) * val).astype(np.float32)


def _recon_phantom(n):
    """Shepp-Logan 缩到 n×n 并施加圆形掩码——与 experiments/recon_study.py:get_phantom 同一构造。"""
    import scipy.ndimage as ndimage
    from skimage.data import shepp_logan_phantom

    import recon as R
    p = shepp_logan_phantom().astype(np.float32)
    p = ndimage.zoom(p, (n / p.shape[0], n / p.shape[1]))
    return (np.clip(p, 0.0, 1.0) * R._circle_mask(n)).astype(np.float32)


def _roi_corr(a, b, n):
    """圆形 ROI 内的零均值单位方差相关系数——与幅度/偏置无关，只看结构是否对得上。
    BP 未归一化（量级差 100×），只能用相关系数与 FBP 公平比较。"""
    import recon as R
    m = R._circle_mask(n) > 0
    x, y = a[m].astype(np.float64), b[m].astype(np.float64)
    x = (x - x.mean()) / (x.std() + 1e-12); y = (y - y.mean()) / (y.std() + 1e-12)
    return float(np.mean(x * y))


def test_dl_recon_guard(check):
    """学习式重建的可用性守卫与推理契约（纯函数，无 Qt / 真实数据）。

    重点不是「模型好不好」——那是 experiments/recon_dl.py 的事——而是：
    模型或 onnxruntime 缺失时必须如实返回不可用（调用方据此保持按钮禁用），
    而不是让用户点一个会报错的按钮；模型在场时推理须保形状、保有限、保值域。
    """
    print("[学习式重建守卫]")
    import recon as R
    from constants import RECON_DL_MODEL, RECON_DL_VIEWS
    check(RECON_DL_VIEWS == 20, f"模型训练视角常量为 20（得 {RECON_DL_VIEWS}）")
    check(R.dl_available("/nonexistent/model.onnx") is False, "模型文件不存在 → 报告不可用")
    check(R.dl_available("") is False, "空路径 → 报告不可用")
    have = R.dl_available(RECON_DL_MODEL)
    print(f"    本机模型就绪={have}（缺失时下列推理断言自动跳过，不算失败）")
    # 权重是 gitignored 的外部文件，CI 上必然缺席，这 12 条推理断言会整块消失而
    # 计数照常「全部通过」——实测藏起权重后 CHECKS total 少 12、failed=0。故显式
    # 记录跳过与否，让「本轮到底验了什么」出现在日志里，而不是靠数字对不上才发现。
    print(f"    {'权重在场，执行下列推理断言' if have else '权重缺席（CI 常态），下列推理断言本轮整块未执行'}")
    if not have:
        return
    rng = np.random.RandomState(0)
    for shape, tag in (((128, 128), '128²·训练尺寸'), ((64, 64), '64²·更小'),
                       ((100, 100), '100²·非8倍数')):
        x = rng.rand(*shape).astype(np.float32)
        out, ms = R.compute_dl_recon(x, RECON_DL_MODEL)
        check(out.shape == shape, f"{tag} 输出形状与输入一致（得 {out.shape}）")
        check(bool(np.isfinite(out).all()), f"{tag} 输出全为有限值")
    # 值域必须【还原到输入的量级】，不能只验「没跑飞」——初版断言写成 -3000<out<3000，
    # 而实现里误用了 _finite_clip（为 DMR/ART 而写，硬 clip 到 [0,1]），输出被压成
    # [0,1] 却照样满足那个宽松区间，bug 就这样被放过了。显示时又会重新归一化，肉眼看不出。
    hu = (rng.rand(64, 64).astype(np.float32) * 1400 - 1000)
    out, _ = R.compute_dl_recon(hu, RECON_DL_MODEL)
    check(bool(np.isfinite(out).all()), "HU 量级输入输出全有限")
    check(out.min() < -100 and out.max() > 100,
          f"HU 输入的输出仍在 HU 量级，未被压到 [0,1]（得 [{out.min():.0f}, {out.max():.0f}]）")
    # 与输入量级同阶：允许网络改变数值，但不该整体漂移一个数量级
    check(abs(out.mean() - hu.mean()) < abs(hu.max() - hu.min()),
          f"输出均值与输入同阶（输入 {hu.mean():.0f} vs 输出 {out.mean():.0f}）")
    # NaN 防护：与 compute_fbp/compute_sinogram 一致，NaN 经卷积会扩散到整幅输出
    bad = rng.rand(64, 64).astype(np.float32); bad[10:14, 10:14] = np.nan
    out, _ = R.compute_dl_recon(bad, RECON_DL_MODEL)
    check(bool(np.isfinite(out).all()), "含 NaN 输入仍产出全有限结果")
    # 会话缓存：第二次调用不应重建 InferenceSession（否则每次重建白等数百毫秒）
    import time as _t
    x = rng.rand(128, 128).astype(np.float32)
    R.compute_dl_recon(x, RECON_DL_MODEL)
    t0 = _t.perf_counter(); R.compute_dl_recon(x, RECON_DL_MODEL)
    t1 = _t.perf_counter(); R.compute_dl_recon(x, RECON_DL_MODEL)
    t2 = _t.perf_counter()
    check(abs((t2 - t1) - (t1 - t0)) < max(t1 - t0, 1e-3) * 3,
          "重复调用耗时稳定（会话已缓存，未每次重建）")


def test_recon_numerics(check):
    """重建算法数值正确性——解析可知的模体 + 已知性质，在 "finite" 之外真正验算法对不对。

    断言全部锚在解析可知或理论恒等的性质上（质量守恒、解析弦长、算子线性、中心切片定理、
    A·x≡Radon、满秩精确还原、迭代单调收敛），而非「上次跑出来是多少」的快照值——后者会把
    bug 一起固化。n=64（解析/FBP/DFR 段）与 n=16（矩阵/迭代段），无真实数据、无 ONNX、
    无 multiprocessing、不写 .matrix_cache。阈值按实测值留足余量（注释标出实测数）。
    """
    print("[重建算法数值正确性]")
    from skimage.metrics import structural_similarity

    import recon as R
    n = 64
    # ---- 1) compute_sinogram：解析可知的正向投影性质 ----
    disk = _recon_disk(n, 0.3)
    theta = R.make_theta(180, 60)
    sino = R.compute_sinogram(disk, theta)
    check(sino.shape == (n, len(theta)), f"弦图 shape=(探测器{n}, 角度{len(theta)}) (得 {sino.shape})")
    # 每角度投影积分 = 图像总质量（线积分守恒，理论恒等）。实测偏差 3.1e-4，阈值 5e-3 留 16× 余量
    col_sums = sino.sum(axis=0)
    dev = float(np.abs(col_sums - disk.sum()).max() / disk.sum())
    check(dev < 5e-3, f"总质量守恒：每角度投影积分 = 图像总和 (最大相对偏差 {dev:.2e})")
    # 均匀圆盘 0° 投影 = 解析弦长 2√(R²-t²)。误差集中在圆盘边界像素化(partial volume)处：
    # 实测 max 0.853 / 峰值 38.4（相对 2.2%），阈值取峰值 5% = 1.92，留 2.25× 余量
    t = np.arange(n) - (n - 1) / 2.0
    chord = 2 * np.sqrt(np.maximum((0.3 * n) ** 2 - t ** 2, 0))
    err = float(np.abs(sino[:, 0] - chord).max())
    check(err < 0.05 * chord.max(), f"均匀圆盘 0° 投影剖面 = 解析弦长 2√(R²-t²) (最大绝对误差 {err:.3f}, 峰值 {chord.max():.1f})")
    # Radon 是线性算子：s(a+b)=s(a)+s(b)。实测 9.5e-06（float32 舍入），阈值 1e-4 留 10× 余量
    a, b = _recon_disk(n, 0.2), _recon_disk(n, 0.35, 0.5)
    lin = float(np.abs(R.compute_sinogram(a + b, theta) - R.compute_sinogram(a, theta) - R.compute_sinogram(b, theta)).max())
    check(lin < 1e-4, f"Radon 变换线性：s(a+b)=s(a)+s(b) (最大偏差 {lin:.2e})")
    # ---- 2) compute_fbp：与真值的 RMSE / SSIM 达阈值 ----
    gt = _recon_phantom(n)
    theta = R.make_theta(180, 180)
    sino = R.compute_sinogram(gt, theta)
    bp_ret, fbp = R.compute_fbp(sino, theta, "ramp")
    m = R._circle_mask(n) > 0
    # 实测 RMSE=0.0869 / SSIM=0.8541。误差底噪来自 n=64 下采样的锐边 + ramp 振铃，对投影数极不敏感
    # （60/90/180 投影下 RMSE=0.0882/0.0872/0.0869，SSIM=0.799/0.845/0.854），故阈值稳健。
    rmse_fbp = float(np.sqrt(np.mean((fbp - gt)[m] ** 2)))
    ssim_fbp = float(structural_similarity(gt, fbp.astype(np.float32), data_range=1.0))
    check(rmse_fbp < 0.12, f"FBP(ramp) 重建 Shepp-Logan：ROI RMSE={rmse_fbp:.4f} < 0.12")
    check(ssim_fbp > 0.75, f"FBP(ramp) 重建 SSIM={ssim_fbp:.4f} > 0.75")
    _, fbp_alias = R.compute_fbp(sino, theta, "Ram-Lak")
    check(np.array_equal(fbp, fbp_alias), "滤波器名 'Ram-Lak' 映射为 'ramp'（UI 名称契约）")
    # ---- 3) compute_bp：必须明显差于 FBP —— 证明滤波真的起作用 ----
    bp = R.compute_bp(sino, theta)
    check(np.array_equal(bp, bp_ret), "compute_fbp 返回的未滤波图 == compute_bp")
    # BP 未归一化且低频过度叠加：用与幅度无关的相关系数比较才公平。实测 BP=0.536 / FBP=0.936
    # （跨 60/90/180 投影极稳定）；阈值 0.7 两侧各留 ~30% 余量
    c_fbp, c_bp = _roi_corr(gt, fbp, n), _roi_corr(gt, bp, n)
    check(c_bp < 0.7 < c_fbp, f"纯反投影模糊：与真值相关 BP={c_bp:.3f} 显著低于 FBP={c_fbp:.3f}")
    rmse_bp = float(np.sqrt(np.mean((bp - gt)[m] ** 2)))
    check(rmse_bp > 10 * rmse_fbp, f"BP RMSE={rmse_bp:.2f} 远大于 FBP RMSE={rmse_fbp:.4f}（低频过度叠加）")
    # ---- 4) compute_dfr：中心切片定理的直流项 + 方位契约 ----
    freq2d, fft1d, dfr = R.compute_dfr(sino, theta)
    check(freq2d.shape == (n, n) and np.all(np.isfinite(freq2d)), "DFR 频域矩阵 n×n 且全有限")
    check(fft1d.shape == sino.shape and float(fft1d.min()) >= 0.0, "DFR 一维谱 log1p 幅度非负、与弦图同形")
    # 中心切片定理的直接推论：二维频域原点 = 图像总质量。实测 |1-比值| ≈ 2e-7（n=32/48/64/96 皆然），
    # 阈值 1e-3 留 4 个数量级余量——任何归一化/零频错位都会让它整数倍地跑掉。
    dc_ratio = float(abs(freq2d[n // 2, n // 2]) / gt.sum())
    check(abs(dc_ratio - 1.0) < 1e-3, f"中心切片定理：频域直流项 |F(0,0)| = 图像总质量 (比值 {dc_ratio:.6f})")
    # compute_dfr 已在内部把朝向校正为与输入同方位，直接 abs 即可（不再有"须自行 rot90"契约）。
    # 实测 n=64 治本后与真值相关 0.906（旧的 rot90 仅 0.689、完全未处理仅 0.012），阈值 0.85 留余量。
    c_dfr = _roi_corr(gt, np.abs(dfr).astype(np.float32), n)
    check(c_dfr > 0.85, f"DFR 输出直接与真值对齐（内部已校正朝向，无需调用方 rot90）：相关={c_dfr:.3f} > 0.85")
    # 偏心脉冲的重建峰值须精确落在输入位置——偶数 n 曾因 np.rot90 绕几何中心 (n-1)/2 而错位 1 像素，已修
    imp = np.zeros((n, n), np.float32); imp[n // 2 - 8, n // 2 + 6] = 1.0; imp *= R._circle_mask(n)
    _, _, dfr_imp = R.compute_dfr(R.compute_sinogram(imp, theta), theta)
    pk = tuple(int(v) for v in np.unravel_index(int(np.argmax(np.abs(dfr_imp))), (n, n)))
    check(pk == (n // 2 - 8, n // 2 + 6), f"偏心脉冲重建峰值精确对齐输入 {(n // 2 - 8, n // 2 + 6)} (得 {pk}；偶数 n 的 1 像素错位已修)")
    # ---- 5) 系统矩阵 + DMR：满秩无噪系统应精确还原 ----
    # 直接调 _matrix_worker 在进程内建阵（n=16 实测 0.08 s）：避开 multiprocessing 与 .matrix_cache 写盘副作用
    n_s = 16
    theta_s = R.make_theta(180, 32)
    _, _, A = R._matrix_worker((0, n_s * n_s, n_s, theta_s))
    img = np.zeros((n_s, n_s), np.float32)
    img[4:9, 4:9] = 1.0; img[9:12, 7:12] = 0.5; img[5:7, 10:13] = 0.75
    img *= R._circle_mask(n_s)
    sino_s = R.compute_sinogram(img, theta_s)
    check(A.shape == (sino_s.size, n_s * n_s), f"系统矩阵 shape=(射线{sino_s.size}, 像素{n_s * n_s}) (得 {A.shape})")
    # A 就是 Radon 的矩阵表示：A·x 必须等于 compute_sinogram(x)。实测 9.5e-07（float32 精度），阈值 1e-4
    fwd = float(np.abs(A @ img.ravel() - sino_s.ravel()).max())
    check(fwd < 1e-4, f"系统矩阵与 Radon 一致：max|A·x - compute_sinogram(x)| = {fwd:.2e}")
    rank = int(np.linalg.matrix_rank(A))
    check(rank == n_s * n_s, f"A 列满秩 rank={rank} = {n_s * n_s}（DMR 有唯一最小二乘解）")
    # 满秩 + 无噪 ⇒ lstsq 应还原到浮点精度。实测 max|err|=1.0e-06，阈值 1e-4 留 100× 余量
    p_vec = sino_s.ravel().astype(np.float32)
    dmr, ms = R.compute_dmr(A, p_vec, n_s)
    err_dmr = float(np.abs(dmr - img).max())
    check(err_dmr < 1e-4, f"DMR 满秩无噪系统精确还原：max|err| = {err_dmr:.2e}")
    check(ms >= 0.0, f"DMR 返回耗时 {ms:.1f} ms")
    # 键由 build_system_matrix 自己给出，不在测试里复刻它的构成——此前这里手拼
    # (n, 角度数, 首, 尾)，于是缓存键的定义改动测试无法发现，而「首尾相同、中间不同」
    # 的角度表撞键这个缺陷，恰恰就藏在那个定义里。
    _, key = R.build_system_matrix(n_s, theta_s, A, None)
    A_c, key_c = R.build_system_matrix(n_s, theta_s, A, key)
    check(A_c is A and key_c == key, "build_system_matrix 命中内存缓存直接复用（不重建、不起子进程）")
    # 长度、首、尾全同但中间不同的两张角度表必须给出不同的键，否则会静默复用错矩阵
    ta = np.array([0, 60, 120, 150, 170], float)
    tb = np.array([0, 5, 10, 15, 170], float)
    ka = R.build_system_matrix(n_s, ta, A, None)[1]
    kb = R.build_system_matrix(n_s, tb, A, None)[1]
    check(ka != kb, f"首尾相同、中间不同的角度表不撞键（{ka} vs {kb}）")
    # ---- 6) ART / SIRT：迭代应收敛，误差随迭代下降 ----
    stop = {"n": 0}
    def _cancel(): stop["n"] += 1; return True          # 定义在循环外：避免闭包捕获循环变量（ruff B023）
    for name, fn in (("ART", R.compute_art), ("SIRT", R.compute_sirt)):
        rmses, resids = [], []
        for it in (1, 5, 20):
            rec, _ = fn(A, p_vec, n_s, it)
            rmses.append(float(np.sqrt(np.mean((rec - img) ** 2))))
            resids.append(float(np.linalg.norm(A @ rec.ravel() - p_vec)))
        # 实测 ART RMSE 0.2126>0.0542>0.0167、残差 30.56>4.29>0.83；
        #      SIRT RMSE 0.2582>0.1618>0.0885、残差 35.22>15.25>5.29——严格单调，余量极大
        check(rmses[0] > rmses[1] > rmses[2], f"{name} RMSE 随迭代单调下降: {rmses[0]:.4f} > {rmses[1]:.4f} > {rmses[2]:.4f}")
        check(resids[0] > resids[1] > resids[2], f"{name} 弦图残差 ‖A·x-p‖ 单调下降: {resids[0]:.2f} > {resids[1]:.2f} > {resids[2]:.2f}")
        check(rmses[2] < 0.5 * rmses[0], f"{name} 20 轮后 RMSE={rmses[2]:.4f} 不足 1 轮的一半（确在收敛）")
        stop["n"] = 0
        rec_c, _ = fn(A, p_vec, n_s, 100, cancel_check=_cancel)
        check(stop["n"] == 1 and float(np.abs(rec_c).max()) == 0.0, f"{name} cancel_check 首轮即停，返回全零初值（不跑满 100 轮）")
        seen = []
        fn(A, p_vec, n_s, 3, progress_cb=seen.append)
        check(seen == [0, 1, 2], f"{name} progress_cb 每轮回调一次 (得 {seen})")
    # Kaczmarz 逐射线更新每轮信息利用率高于 SIRT 的同步更新——教科书性质。实测 0.0167 vs 0.0885（5×）
    art20, _ = R.compute_art(A, p_vec, n_s, 20)
    sirt20, _ = R.compute_sirt(A, p_vec, n_s, 20)
    r_art = float(np.sqrt(np.mean((art20 - img) ** 2))); r_sirt = float(np.sqrt(np.mean((sirt20 - img) ** 2)))
    check(r_art < r_sirt, f"同迭代数下 ART 收敛快于 SIRT: RMSE {r_art:.4f} < {r_sirt:.4f}")
    check(float(art20.min()) >= 0.0 and float(sirt20.min()) >= 0.0, "ART/SIRT 非负约束生效")


def test_asdpocs_numerics(check):
    """ASD-POCS（TV 正则化）纯函数单测——合成小系统，无 Qt / 真实数据。

    由来：ASD-POCS 的三个易错点都不会让代码报错，只会让它安静地变成另一个算法：
    dtvg 每轮重新初始化（永不退火）、TV 步不做 L2 归一化（α 绑死在 A/p 的尺度上）、
    返回 TV 步之后的图而非 POCS 步之后的 f_res。故逐条锁死。
    """
    print("[ASD-POCS / TV 正则化重建]")
    import numpy as np

    import recon as R
    n_s = 12
    img = np.zeros((n_s, n_s), np.float32)
    img[3:9, 3:9] = 1.0          # 分片常数方块：TV 先验的理想对象
    theta = R.make_theta(180.0, 16)
    sino = R.compute_sinogram(img, theta)
    p_vec = sino.ravel().astype(np.float32)
    A, _ = R.build_system_matrix(n_s, theta, None, None)

    # ---- 1) TV 梯度必须与有限差分一致 ----
    # 这是整个算法的承重细节：梯度错了，TV 步会朝错误方向走，而 RMSE 仍可能下降
    # （因为 POCS 步本身就在收敛），缺陷会被掩盖成「TV 没什么用」。
    rng = np.random.default_rng(1)
    f = rng.random((9, 9))

    def _tv_norm(g):
        gp = np.pad(g, 1, mode="edge")
        c = gp[1:-1, 1:-1]
        return float(np.sum(np.sqrt((c - gp[0:-2, 1:-1]) ** 2
                                    + (c - gp[1:-1, 0:-2]) ** 2 + 1e-8)))

    ana = R._tv_grad(f)
    h, worst = 1e-6, 0.0
    for s_i in range(9):
        for t_i in range(9):
            fp = f.copy(); fp[s_i, t_i] += h
            fm = f.copy(); fm[s_i, t_i] -= h
            worst = max(worst, abs((_tv_norm(fp) - _tv_norm(fm)) / (2 * h) - ana[s_i, t_i]))
    check(worst < 1e-6, f"_tv_grad 与有限差分一致（最大偏差 {worst:.2e}）")

    # ---- 2) a=0 且 beta_red=1 时必须逐 bit 退化为 ART ----
    # 这一条同时锁住两件事：POCS 步就是带松弛的 ART（beta=1 时即原式），以及
    # 返回的是 f_res（POCS 之后、TV 之前）。若误返回 TV 步之后的图，即便 dtvg=0
    # 也会因多一次 reshape/拷贝路径而暴露差异；若 dtvg 未按 a 归零则直接不等。
    for k in (1, 3, 7):
        art, _ = R.compute_art(A, p_vec, n_s, k)
        asd, _ = R.compute_asdpocs(A, p_vec, n_s, k, a=0.0, beta_red=1.0)
        check(np.array_equal(art, asd),
              f"a=0、beta_red=1 时 ASD-POCS 逐 bit 等于 ART（{k} 轮，"
              f"最大差 {float(np.abs(art - asd).max()):.1e}）")

    # ---- 3) _tv_grad 必须是零次齐次（尺度不变）----
    # 这是 α 能跨几何/离散化移植的根据：TV 梯度尺度不变 ⇒ ‖df‖ 尺度不变 ⇒
    # 步长 dtvg/‖df‖·df 与 dtvg 同尺度，而 dtvg = a·d_p 随 d_p 走，于是 a 无量纲。
    # 少了 L2 归一化这一步，a 就绑死在特定的 A 与 p 尺度上，文献值不再可搬。
    # （注意不能在 compute_asdpocs 的出口测尺度协变：_finite_clip 截到绝对区间
    #   [0,1]，那一步本就不是尺度协变的，实测偏差达 24%——测错了层。）
    # 齐次性只是**近似**成立：sqrt 里的 eps=1e-8 在相邻像素几乎相等处会主导分母，
    # 那些位置的比值对尺度敏感。实测最坏 4.75e-05（c=0.5），故阈值取 1e-3——
    # 仍比"漏掉 L2 归一化"的后果小三个量级以上（那会给出 O(1) 或 O(c) 的偏差）。
    for c in (0.5, 2.0, 7.0):
        dev = float(np.abs(R._tv_grad(c * f) - ana).max())
        check(dev < 1e-3, f"_tv_grad(c·f) ≈ _tv_grad(f)，c={c}（最大偏差 {dev:.2e}）")

    # ---- 4) TV 步确实生效，且 a 越大偏离纯 ART 越远 ----
    # 若 dtvg 被误写成每轮重新按 a·d_p 赋值，随 d_p 衰减 a 的影响会被冲淡；
    # 只初始化一次时，a 的影响必须单调体现在与 a=0（纯 ART）的距离上。
    base, _ = R.compute_asdpocs(A, p_vec, n_s, 15, a=0.0)
    devs = [float(np.abs(R.compute_asdpocs(A, p_vec, n_s, 15, a=aa)[0] - base).max())
            for aa in (0.05, 0.2, 0.8)]
    check(devs[0] < devs[1] < devs[2],
          f"与纯 ART 的偏离随 a 单调增大（{devs[0]:.3f} < {devs[1]:.3f} < {devs[2]:.3f}）")

    # ---- 5) POCS 步保证数据残差随轮数下降 ----
    resids = [float(np.linalg.norm(A @ R.compute_asdpocs(A, p_vec, n_s, k)[0].ravel()
                                   - p_vec)) for k in (1, 5, 20)]
    check(resids[0] > resids[1] > resids[2],
          f"数据残差 ‖A·x−p‖ 随轮数单调下降（{resids[0]:.2f} > {resids[1]:.2f} > {resids[2]:.2f}）")

    # ---- 6) 非负约束与接口约定 ----
    asd20, _ = R.compute_asdpocs(A, p_vec, n_s, 20)
    check(float(asd20.min()) >= 0.0, "ASD-POCS 非负约束生效")
    stop = {"n": 0}
    def _cancel(): stop["n"] += 1; return True
    rec_c, _ = R.compute_asdpocs(A, p_vec, n_s, 100, cancel_check=_cancel)
    check(stop["n"] == 1 and float(np.abs(rec_c).max()) == 0.0,
          "ASD-POCS cancel_check 首轮即停，返回全零初值")
    seen = []
    R.compute_asdpocs(A, p_vec, n_s, 3, progress_cb=seen.append)
    check(seen == [0, 1, 2], f"ASD-POCS progress_cb 每轮回调一次（得 {seen}）")


def test_recon_pipeline_helpers(check):
    """重建预处理/上采样纯函数直接单测——合成数组，无 Qt / 真实数据 / 系统矩阵。"""
    print("[重建预处理/上采样纯函数]")
    import recon as R
    check(len(R.make_theta(180)) == 180 and float(R.make_theta(180)[-1]) == 179.0, "make_theta 省略 n_proj 时每度一个投影（向后兼容）")
    big = np.zeros((100, 80), np.float32); big[20:60, 20:60] = 1.0; big[0, 0] = 1.0  # 角落故意置 1，验掩码
    img_s, sino, theta = R.prepare_small_image(big, 32, 180, 90)
    check(img_s.shape == (32, 32) and sino.shape == (32, 90) and len(theta) == 90, f"prepare_small_image 缩放到 32² 并出 (32,90) 弦图 (得 {img_s.shape}, {sino.shape})")
    check(float(img_s.min()) >= 0.0 and float(img_s.max()) <= 1.0, f"缩放后 clip 在 [0,1]（防样条插值 Gibbs 过冲，得 [{img_s.min():.3f}, {img_s.max():.3f}]）")
    outside = R._circle_mask(32) == 0
    check(bool(np.all(img_s[outside] == 0)) and float(img_s[0, 0]) == 0.0, "圆形掩码生效：圆外恒为 0（角落原有值被掩掉，避免误差图虚假大误差）")
    check(bool(np.allclose(sino, R.compute_sinogram(img_s, theta))), "返回的弦图 == compute_sinogram(返回的小图)（三元组自洽）")
    up = R.upscale_recon(img_s, 32)
    check(up.shape == (256, 256), f"upscale_recon 32² → 256²（scale=8）(得 {up.shape})")
    check(bool(np.all(up[0:8, 0:8] == img_s[0, 0])) and bool(np.all(up[8:16, 0:8] == img_s[1, 0])), "kron 严格像素块复制（非插值，保留像素块感）")
    same = np.zeros((256, 256), np.float32)
    check(R.upscale_recon(same, 256) is same, "n=256 时 scale=1，原数组原样返回（不复制）")


def test_quantify_high_label(check):
    """标签含 254/255 时的器官定量：scipy 在 uint8 下 labels.max()+2 溢出会崩。

    背景：MANUAL_TRACK_LABEL = 255 是 3D 追踪工具的专属标签，追踪完立刻调用
    _update_organ_stats() → 必崩。而 299 项测试全绿——因为测试里的定量用例
    从没用过 255 这一档标签，是纯粹的取值盲区。
    """
    print("[高位标签器官定量（uint8 溢出防护）]")
    import quantify
    from constants import MANUAL_TRACK_LABEL
    rng = np.random.RandomState(0)
    vol = rng.uniform(-1000, 400, (6, 32, 32)).astype(np.float32)
    names = {5: ("肝", "Liver"), MANUAL_TRACK_LABEL: ("手动追踪", "Manual")}
    for tag, labels in (("只含 255（3D 追踪后）", [MANUAL_TRACK_LABEL]),
                        ("同时含 5 与 255", [5, MANUAL_TRACK_LABEL]),
                        ("只含 254（边界）", [254])):
        msk = np.zeros(vol.shape, np.uint8)
        for i, lab in enumerate(labels):
            msk[i, 4 + i * 8:12 + i * 8, 4:12] = lab
        crashed, st = False, []
        try:
            st = quantify.compute_organ_stats(vol, msk, (1., 1., 1.), names)
        except Exception as ex:
            crashed = True; print("   ", type(ex).__name__, ex)
        check(not crashed and len(st) == len(labels),
              f"{tag} 定量不崩且返回 {len(labels)} 项（得 {len(st)}）")
        # 不能只验「不崩」：加宽类型后数值必须仍与逐标签手算一致
        if st:
            ok = all(abs(r['mean_hu'] - float(vol[msk == r['id']].mean())) < 1e-3 for r in st)
            check(ok, f"{tag} 均值与手算逐项一致")


def test_quantify(check):
    """器官定量纯函数直接单测——用合成数组，不构造 MedicalViewer，证明逻辑已解耦。"""
    print("[器官定量纯函数 quantify.compute_organ_stats]")
    import quantify
    vol = np.zeros((4, 4, 4), np.float32)
    mask = np.zeros((4, 4, 4), np.uint8)
    for z, y, x in [(0, 0, 0), (0, 0, 1), (0, 0, 2), (0, 0, 3), (0, 1, 0)]:  # 器官2：5 体素 HU=50
        mask[z, y, x] = 2; vol[z, y, x] = 50.0
    for z, y, x in [(1, 0, 0), (1, 0, 1), (1, 0, 2)]:                        # 器官5：3 体素 HU=100
        mask[z, y, x] = 5; vol[z, y, x] = 100.0
    spacing = (2.0, 2.0, 3.0)            # 单体素 vox_ml = 2*2*3/1000 = 0.012 mL
    names = {2: ("肾", "Kidney")}        # 5 号故意不登记，测回退命名
    rows = quantify.compute_organ_stats(vol, mask, spacing, names)
    check(len(rows) == 2, f"检出 2 个器官 (得 {len(rows)})")
    check(rows[0]['id'] == 2 and rows[1]['id'] == 5, "按体积降序（器官2 5体素在前）")
    r2, r5 = rows[0], rows[1]
    check(r2['voxels'] == 5 and abs(r2['volume_ml'] - 5 * 0.012) < 1e-9,
          f"器官2 体积 = 5×0.012 mL (得 {r2['volume_ml']:.4f})")
    check(abs(r2['mean_hu'] - 50.0) < 1e-6, f"器官2 平均 HU=50 (得 {r2['mean_hu']})")
    check(r2['name_zh'] == "肾" and r2['name_en'] == "Kidney", "器官2 名称查表命中")
    check(r5['name_zh'] == "类5" and r5['name_en'] == "cls5", "器官5 未登记 → 回退名 类5/cls5")
    check(abs(r5['mean_hu'] - 100.0) < 1e-6, "器官5 平均 HU=100")
    # 恒定区域的离散度必须为 0（上面两个器官内 HU 全同）——独立可验算，不抄实现
    check(abs(r2['sd_hu']) < 1e-6 and abs(r5['sd_hu']) < 1e-6, "HU 恒定区域 SD=0")
    check(abs(r2['median_hu'] - 50.0) < 1e-6 and abs(r2['min_hu'] - 50.0) < 1e-6
          and abs(r2['max_hu'] - 50.0) < 1e-6, "HU 恒定区域 median/min/max 均=50")
    # 非恒定区域：器官7 取 4 个已知值 [0,10,20,90]，各统计量可手算
    vol2 = np.zeros((4, 4, 4), np.float32); mask2 = np.zeros((4, 4, 4), np.uint8)
    for k, hv in enumerate([0.0, 10.0, 20.0, 90.0]):
        mask2[2, 0, k] = 7; vol2[2, 0, k] = hv
    r7 = quantify.compute_organ_stats(vol2, mask2, spacing, {})[0]
    check(abs(r7['mean_hu'] - 30.0) < 1e-6, f"器官7 mean=(0+10+20+90)/4=30 (得 {r7['mean_hu']})")
    check(abs(r7['median_hu'] - 15.0) < 1e-6, f"器官7 median=(10+20)/2=15 (得 {r7['median_hu']})")
    check(abs(r7['min_hu'] - 0.0) < 1e-6 and abs(r7['max_hu'] - 90.0) < 1e-6, "器官7 min=0 max=90")
    # 总体标准差(ddof=0)：√(((0-30)²+(10-30)²+(20-30)²+(90-30)²)/4) = √1250 = 35.3553…
    check(abs(r7['sd_hu'] - np.sqrt(1250.0)) < 1e-4, f"器官7 总体标准差=√1250≈35.36 (得 {r7['sd_hu']:.4f})")
    check(r7['p5_hu'] <= r7['median_hu'] <= r7['p95_hu'], "p5 ≤ median ≤ p95 单调有序")
    check(quantify.compute_organ_stats(vol, np.zeros((4, 4, 4), np.uint8), spacing, names) == [],
          "空蒙版返回空列表")


def test_mesh3d(check):
    """器官三维表面重建纯函数直接单测——用解析球体验算，不构造 MedicalViewer。"""
    print("[三维表面重建纯函数 mesh3d]")
    import mesh3d as M
    N, R = 48, 15.0
    zz, yy, xx = np.ogrid[:N, :N, :N]
    c = (N - 1) / 2
    mask = (((zz - c) ** 2 + (yy - c) ** 2 + (xx - c) ** 2) <= R * R).astype(np.uint8) * 7
    v_exact, a_exact = 4 / 3 * np.pi * R ** 3, 4 * np.pi * R ** 2
    # 默认流程 = 提取 → Taubin 平滑 → 顶点聚类减面（与 3D Slicer 表面模型工作流一致）
    verts, faces = M.extract_surface(mask, 7, (1.0, 1.0, 1.0), step=1)
    check(len(verts) > 0 and faces.shape[1] == 3, f"提取出三角网格 (顶点 {len(verts)}, 面 {len(faces)})")
    s = M.mesh_shape_stats(verts, faces)
    err_v = abs(s['volume_mm3'] - v_exact) / v_exact
    check(err_v < 0.02, f"默认流程体积对解析球体误差 <2% (得 {err_v * 100:.2f}%)")
    # 平滑是否真起作用：关掉后处理，表面积必须明显更差。这条同时钉住
    # 「平滑不可省」与「体积不被平滑破坏」两件事，是本模块最关键的断言。
    vr, fr = M.extract_surface(mask, 7, (1.0, 1.0, 1.0), step=1, smooth=0, decimate_grid=0)
    sr = M.mesh_shape_stats(vr, fr)
    ratio_raw = sr['surface_area_mm2'] / a_exact
    ratio_sm = s['surface_area_mm2'] / a_exact
    check(ratio_raw > 1.05, f"未平滑时表面积高估 >5%（体素阶梯效应确实存在）(得 {(ratio_raw - 1) * 100:+.2f}%)")
    # 比的是【误差】(ratio-1) 而非 ratio 本身：ratio 恒接近 1，直接比会永假
    check((ratio_sm - 1) < (ratio_raw - 1) / 2,
          f"平滑把面积误差压掉一半以上 ({(ratio_raw - 1) * 100:+.2f}% → {(ratio_sm - 1) * 100:+.2f}%)")
    check(abs(s['volume_mm3'] - sr['volume_mm3']) / sr['volume_mm3'] < 0.01,
          "Taubin 平滑几乎不改变体积（正负交替抵消收缩，非纯 Laplacian 的持续缩水）")
    check(len(faces) < len(fr), f"减面确实减少了面数 ({len(fr):,} → {len(faces):,})")
    check(s['sphericity'] > sr['sphericity'], f"平滑后球形度更接近 1 ({sr['sphericity']:.4f} → {s['sphericity']:.4f})")
    # 各向异性 spacing：层厚翻倍则体积翻倍——验证 spacing 确实按 (z,y,x) 传对了
    s2 = M.mesh_shape_stats(*M.extract_surface(mask, 7, (1.0, 1.0, 2.0), step=1))
    check(abs(s2['volume_mm3'] / s['volume_mm3'] - 2.0) < 0.05,
          f"层厚×2 → 体积×2（spacing 轴序正确）(得 {s2['volume_mm3'] / s['volume_mm3']:.3f})")
    # 空网格边界：不存在的标签不得抛异常
    ev, ef = M.extract_surface(mask, 99, (1.0, 1.0, 1.0))
    check(len(ev) == 0 and len(ef) == 0, "不存在的标签 → 返回空网格")
    es = M.mesh_shape_stats(ev, ef)
    check(es['volume_mm3'] == 0.0 and es['sphericity'] == 0.0, "空网格统计量全 0（不返回 nan）")
    check(int(M.render_mesh(ev, ef, size=32)[..., 3].sum()) == 0, "空网格渲染为全透明")
    # 渲染：形状/类型正确，且画出了东西
    img = M.render_mesh(verts, faces, size=120)
    check(img.shape == (120, 120, 4) and img.dtype == np.uint8, f"渲染输出 RGBA {img.shape}")
    check(int((img[..., 3] > 0).sum()) > 120 * 120 * 0.1, "渲染覆盖足够像素（球体应占可观面积）")
    # 不同视角应给出不同图像——否则说明旋转没生效
    img2 = M.render_mesh(verts, faces, size=120, azimuth=90.0, elevation=60.0)
    check(not np.array_equal(img, img2), "不同 azimuth/elevation 渲染结果不同（旋转生效）")
    # STL：facet 数必须等于面数，且首尾为 solid/endsolid
    stl = M.to_stl_bytes(verts, faces, "sphere")
    check(stl.count(b'facet normal') == len(faces), f"STL facet 数 = 面数 {len(faces)}")
    check(stl.startswith(b'solid sphere') and stl.rstrip().endswith(b'endsolid sphere'), "STL 首尾标记正确")
    check(M.to_stl_bytes(ev, ef, "empty").count(b'facet normal') == 0, "空网格导出合法的空 STL")


def test_projection(check):
    """厚层投影纯函数直接单测——合成体积，断言值均可手算。"""
    print("[厚层投影纯函数 projection]")
    import projection as P
    from constants import AXIAL, CORONAL, SAGITTAL
    # 体积 (4,3,2)：第 z 层全为 z*10 → 沿 z 投影的结果可直接心算
    vol = np.zeros((4, 3, 2), np.float32)
    for z in range(4):
        vol[z] = z * 10.0
    # 关键契约：thickness=1 必须与直接切片逐元素相同，否则会悄悄改变既有渲染行为
    for pl, idx, ref in ((AXIAL, 2, vol[2, :, :]), (CORONAL, 1, vol[:, 1, :]), (SAGITTAL, 0, vol[:, :, 0])):
        got = P.project(vol, pl, idx, thickness=1)
        check(got.shape == ref.shape and bool(np.array_equal(got, ref)),
              f"thickness=1 与直接切片完全一致 (plane={pl}, shape={got.shape})")
    # z=1..3 三层的 MIP=30、MinIP=10、AIP=20（(10+20+30)/3）
    mx = P.project(vol, AXIAL, 2, thickness=3, mode='max')
    mn = P.project(vol, AXIAL, 2, thickness=3, mode='min')
    av = P.project(vol, AXIAL, 2, thickness=3, mode='mean')
    check(float(mx.max()) == 30.0 and float(mx.min()) == 30.0, f"MIP 取层块最大值=30 (得 {float(mx.max())})")
    check(float(mn.max()) == 10.0, f"MinIP 取层块最小值=10 (得 {float(mn.max())})")
    check(abs(float(av.max()) - 20.0) < 1e-6, f"AIP 取层块均值=(10+20+30)/3=20 (得 {float(av.max())})")
    # 厚度超出体积：夹到边界且不抛异常，仍返回该平面的正确形状
    big = P.project(vol, AXIAL, 0, thickness=99, mode='max')
    check(big.shape == (3, 2) and float(big.max()) == 30.0, f"厚度超界 → 夹到全体积 (得 {big.shape}, max={float(big.max())})")
    # 层块范围：中心 5、厚度 4、长度 10 → [3,7)；靠上边界时回推保证足额厚度
    check(P.slab_bounds(5, 4, 10) == (3, 7), f"slab_bounds(5,4,10)=(3,7) (得 {P.slab_bounds(5, 4, 10)})")
    check(P.slab_bounds(9, 4, 10) == (6, 10), f"靠边界回推保足额厚度 (得 {P.slab_bounds(9, 4, 10)})")
    # 毫米换算：Axial 沿 z 用层厚，Coronal/Sagittal 沿平面内轴用像素间距——物理尺度不同
    check(abs(P.thickness_mm(5, AXIAL, 0.7, 1.25) - 6.25) < 1e-9, "Axial 5 层 × 层厚1.25 = 6.25mm")
    check(abs(P.thickness_mm(5, CORONAL, 0.7, 1.25) - 3.5) < 1e-9, "Coronal 5 层 × 像素间距0.7 = 3.5mm")
    bad = False
    try:
        P.project(vol, AXIAL, 0, mode='median')
    except ValueError:
        bad = True
    check(bad, "非法投影模式抛 ValueError")


def test_registration(check):
    """二维刚性配准纯函数单测——合成位移/旋转，断言可手算的量与方向。"""
    print("[刚性配准纯函数 registration]")
    import scipy.ndimage as ndi

    import registration as REG
    rng = np.random.default_rng(3)
    # 造一个有结构的图（纯噪声无法配准；纯常数则相关系数无定义）
    base = np.zeros((96, 96), np.float32)
    base[20:60, 25:70] = 300.0
    base[35:45, 40:55] = -200.0
    base += rng.normal(0, 5, base.shape).astype(np.float32)
    check(abs(REG.normalized_cross_correlation(base, base) - 1.0) < 1e-9, "NCC(自身)=1")
    check(REG.normalized_cross_correlation(base, np.zeros_like(base)) == 0.0,
          "NCC 对常数图返回 0（无定义时不返回 nan）")
    # 平移估计：返回的必须是「moving 相对 ref 的位移」，符号与构造一致。
    # 这条方向断言极其重要——符号写反时位移【数值仍完全正确】、图看着也动了，
    # 但对齐结果会更歪（实测 MAE 从 262 涨到 355），属静默失真。
    for ts in ((7, -5), (-11, 8), (0, 0)):
        moved = ndi.shift(base, ts, order=1, mode='nearest')
        est = REG.estimate_translation(base, moved)
        check(est == ts, f"平移估计 {ts} → {est}（符号即 moving 相对 ref 的位移）")
    # apply_rigid 必须把图对回去：MAE 应大幅下降、NCC 应逼近 1
    moved = ndi.shift(base, (9, -6), order=1, mode='nearest')
    r = REG.register_rigid(base, moved, max_angle=0)          # 只搜平移
    aligned = REG.apply_rigid(moved, r['angle_deg'], r['shift_yx'])
    mae0 = float(np.abs(base - moved).mean())
    mae1 = float(np.abs(base - aligned).mean())
    check(r['shift_yx'] == (9, -6) and r['applied'], f"仅平移模式估出 (9,-6) 并采用 (得 {r['shift_yx']})")
    check(mae1 < mae0 / 3, f"配准后 MAE 大幅下降 ({mae0:.1f} → {mae1:.1f} HU)")
    check(r['ncc_after'] > r['ncc_before'], f"配准后 NCC 提升 ({r['ncc_before']:.4f} → {r['ncc_after']:.4f})")
    # 旋转+平移：角度应被搜到（步长 0.5°，故允许半步误差）
    moved2 = ndi.shift(ndi.rotate(base, 3.0, reshape=False, order=1, mode='nearest'),
                       (6, -4), order=1, mode='nearest')
    r2 = REG.register_rigid(base, moved2, max_angle=5.0, angle_step=0.5)
    check(abs(r2['angle_deg'] - 3.0) <= 0.5, f"刚性模式估出旋转 ≈3.0° (得 {r2['angle_deg']:+.1f}°)")
    check(r2['ncc_after'] > r2['ncc_before'],
          f"刚性配准提升 NCC ({r2['ncc_before']:.4f} → {r2['ncc_after']:.4f})")
    # 安全阀：两张无关的图配不出提升时，必须拒绝而不是硬套一个变换
    other = rng.normal(0, 50, base.shape).astype(np.float32)
    r3 = REG.register_rigid(base, other, max_angle=0)
    if not r3['applied']:
        check(r3['angle_deg'] == 0.0 and r3['shift_yx'] == (0, 0),
              "配准无提升时安全阀生效：变换归零且 applied=False")
    else:
        check(r3['ncc_after'] >= r3['ncc_before'], "若采用配准，则 NCC 必不低于配准前")
    # 尺寸不同必须显式报错，而非静默给出无意义结果
    raised = False
    try:
        REG.register_rigid(base, np.zeros((50, 50), np.float32))
    except ValueError:
        raised = True
    check(raised, "尺寸不同抛 ValueError")
    # 非有限输入不得让估计崩溃（畸形 DICOM 可产出 NaN/Inf）
    bad = base.copy(); bad[0, 0] = np.nan; bad[1, 1] = np.inf
    est_bad = REG.estimate_translation(base, bad)
    check(isinstance(est_bad, tuple) and len(est_bad) == 2, f"含 NaN/Inf 时仍返回合法位移 {est_bad}")


def test_followup(check):
    """随访对比定量纯函数直接单测——合成切片，不构造 MedicalViewer。断言值均可手算。"""
    print("[随访对比定量纯函数 followup]")
    import followup as F
    # 可比性守卫：形状不同必须拒绝，而不是强行 resize 制造「看起来能比」的假象
    ok, why = F.can_compare(np.zeros((4, 4), np.float32), np.zeros((4, 5), np.float32))
    check(not ok and "尺寸不同" in why, f"矩阵尺寸不同 → 拒绝比较 ({why})")
    ok, _ = F.can_compare(np.zeros((4, 4), np.float32), np.zeros((4, 4), np.float32))
    check(ok, "同形切片 → 可比")
    # 差值统计：prev 全 0，cur 为 [0,10,20,90] → 差值即 cur 本身，各量可手算
    prev = np.zeros((2, 2), np.float32)
    cur = np.array([[0.0, 10.0], [20.0, 90.0]], np.float32)
    s = F.compare_slices(cur, prev)
    check(abs(s['mean_diff'] - 30.0) < 1e-6, f"mean_diff=(0+10+20+90)/4=30 (得 {s['mean_diff']})")
    check(abs(s['mae'] - 30.0) < 1e-6, f"mae=30（差值全非负，等于 mean_diff）(得 {s['mae']})")
    check(abs(s['rmse'] - np.sqrt((0 + 100 + 400 + 8100) / 4)) < 1e-4,
          f"rmse=√((0+100+400+8100)/4)=√2150≈46.37 (得 {s['rmse']:.4f})")
    check(abs(s['sd_diff'] - np.sqrt(1250.0)) < 1e-4, f"sd_diff=√1250≈35.36 (得 {s['sd_diff']:.4f})")
    check(abs(s['max_abs'] - 90.0) < 1e-6, "max_abs=90")
    # 完全相同的两张切片：差值恒为 0，相关系数为 1
    same = np.array([[1.0, 2.0], [3.0, 4.0]], np.float32)
    s2 = F.compare_slices(same, same)
    check(s2['mean_diff'] == 0 and s2['mae'] == 0 and s2['rmse'] == 0, "相同切片 → 差值统计全为 0")
    check(abs(s2['corr'] - 1.0) < 1e-9, f"相同切片 → 相关系数=1 (得 {s2['corr']})")
    # 有符号性：cur 比 prev 低时 mean_diff 必须为负（正=密度升高的约定）
    s3 = F.compare_slices(np.zeros((2, 2), np.float32), np.full((2, 2), 50.0, np.float32))
    check(s3['mean_diff'] == -50.0, f"当前低于既往 → mean_diff 为负 (得 {s3['mean_diff']})")
    # 常数切片方差为 0，相关系数无定义 → 必须返回 nan 而非崩溃或给出假值
    check(np.isnan(s3['corr']), "常数切片 → 相关系数返回 nan（无定义，不编造）")
    # 差值渲染：0 差异全透明；正负分属暖/冷色；饱和阈值处不透明度最高
    rgba = F.diff_to_rgba(np.array([[0.0, 300.0], [-300.0, 0.0]], np.float32), clip_hu=200.0)
    check(rgba.shape == (2, 2, 4) and rgba.dtype == np.uint8, f"差值图 RGBA 形状/类型 (得 {rgba.shape})")
    check(int(rgba[0, 0, 3]) == 0 and int(rgba[1, 1, 3]) == 0, "零差异处完全透明")
    check(int(rgba[0, 1, 0]) > int(rgba[0, 1, 2]) and int(rgba[1, 0, 2]) > int(rgba[1, 0, 0]),
          "正差值偏暖色、负差值偏冷色（超阈值已 clip）")
    # 非有限输入防御：畸形 DICOM（异常 RescaleSlope / 损坏像素）可产出 NaN/±Inf HU。
    # 不中和的话统计量整片变 nan 并直接显示到界面（"Δnan 绝对差 nan"），
    # 差值图转 uint8 更是未定义行为——会把"无法计算"渲染成看似真实的颜色。
    for nm, bad in (("NaN", np.nan), ("+Inf", np.inf), ("-Inf", -np.inf)):
        a = np.zeros((3, 3), np.float32); a[0, 0] = bad
        st = F.compare_slices(a, np.zeros((3, 3), np.float32))
        finite = all(np.isfinite(v) for k, v in st.items() if k != 'corr')
        check(finite, f"切片含 {nm} → 差值统计仍全为有限值 (mean_diff={st['mean_diff']:.1f})")
    img_bad = F.diff_to_rgba(np.array([[np.nan, np.inf], [-np.inf, 0.0]], np.float32))
    check(img_bad.dtype == np.uint8 and img_bad.shape == (2, 2, 4),
          "差值图对 NaN/±Inf 输入仍产出合法 uint8 RGBA")

    from types import SimpleNamespace
    cur_ds = SimpleNamespace(ImageOrientationPatient=(1, 0, 0, 0, 1, 0),
                             ImagePositionPatient=(10.0, -20.0, 5.0),
                             FrameOfReferenceUID='1.2.3.4')
    same_origin_z_shift = SimpleNamespace(ImageOrientationPatient=(1, 0, 0, 0, 1, 0),
                                          ImagePositionPatient=(10.0, -20.0, 35.0),
                                          FrameOfReferenceUID='1.2.3.4')
    offset_100mm = SimpleNamespace(ImageOrientationPatient=(1, 0, 0, 0, 1, 0),
                                   ImagePositionPatient=(110.0, -20.0, 5.0),
                                   FrameOfReferenceUID='1.2.3.4')
    diff_for = SimpleNamespace(ImageOrientationPatient=(1, 0, 0, 0, 1, 0),
                               ImagePositionPatient=(10.0, -20.0, 5.0),
                               FrameOfReferenceUID='1.2.3.999')
    missing_for = SimpleNamespace(ImageOrientationPatient=(1, 0, 0, 0, 1, 0),
                                  ImagePositionPatient=(10.0, -20.0, 5.0))
    shifted_diff_for = SimpleNamespace(ImageOrientationPatient=(1, 0, 0, 0, 1, 0),
                                       ImagePositionPatient=(110.0, -20.0, 5.0),
                                       FrameOfReferenceUID='1.2.3.999')
    flipped_iop = SimpleNamespace(ImageOrientationPatient=(-1, 0, 0, 0, 1, 0),
                                  ImagePositionPatient=(10.0, -20.0, 5.0),
                                  FrameOfReferenceUID='1.2.3.4')
    non_ortho = SimpleNamespace(ImageOrientationPatient=(1, 0, 0, 0.5, 1, 0),
                                ImagePositionPatient=(10.0, -20.0, 5.0),
                                FrameOfReferenceUID='1.2.3.4')
    z_off = F.inplane_origin_offset_mm(cur_ds, same_origin_z_shift)
    off_100 = F.inplane_origin_offset_mm(cur_ds, offset_100mm)
    check(z_off is not None and abs(z_off) < 1e-9 and F.same_inplane_grid(cur_ds, same_origin_z_shift),
          "法向 z 轴层间差保持同一平面内网格")
    check(off_100 is not None and abs(off_100 - 100.0) < 1e-6 and not F.same_inplane_grid(cur_ds, offset_100mm),
          "平面内原点错开 100 mm 精确检出并拒绝同网格比较")
    check(F.inplane_origin_offset_mm(cur_ds, diff_for) is None and not F.same_inplane_grid(cur_ds, diff_for),
          "FrameOfReferenceUID 不同时即使方向/原点数值相同也拒绝对齐")
    check(F.inplane_origin_offset_mm(cur_ds, missing_for) is None and not F.same_inplane_grid(cur_ds, missing_for),
          "FrameOfReferenceUID 缺失时拒绝无依据同网格比较")
    rigid_shift = np.array([[1, 0, 0, -100], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]], float)
    bad_scale = np.diag([2.0, 1.0, 1.0, 1.0])
    check(F.same_inplane_grid(cur_ds, shifted_diff_for, prior_to_cur_lps=rigid_shift),
          "跨参照系提供有效三维刚性变换且平面内原点对齐时允许比较")
    check(not F.same_inplane_grid(cur_ds, shifted_diff_for, prior_to_cur_lps=bad_scale),
          "非刚性变换不能冒充跨参照系对齐依据")
    check(F.inplane_origin_offset_mm(cur_ds, flipped_iop) is None and not F.same_inplane_grid(cur_ds, flipped_iop),
          "方向余弦不一致时平面内对齐返回失败")
    check(F.inplane_origin_offset_mm(cur_ds, non_ortho) is None and not F.same_inplane_grid(cur_ds, non_ortho),
          "非正交方向余弦或缺失原点时平面内对齐返回失败")


def test_lung_fallback(check):
    """AI 数学降级纯函数直接单测——合成体积，不构造推理线程/MedicalViewer。"""
    print("[AI 数学降级纯函数 segmentation.segment_lungs_fallback]")
    import segmentation
    from constants import LUNG_FALLBACK_LABEL
    vol = np.zeros((6, 12, 12), np.float32)   # 全软组织 HU=0（非空气）
    vol[2:4, 4:8, 4:8] = -900.0               # 内部肺区（不触边界）：2×4×4=32 体素空气
    vol[0, 0, 0] = -1000.0                     # 体外空气（触边界角）：应被剔除
    mask = segmentation.segment_lungs_fallback(vol)
    check(mask.dtype == np.uint8 and mask.shape == vol.shape, "返回 uint8 同形状蒙版")
    got = int((mask == LUNG_FALLBACK_LABEL).sum())
    check(got == 32, f"内部肺区被标 32 体素 (得 {got})")
    check(mask[0, 0, 0] == 0, "体外空气（触边界）被剔除")
    check(int(segmentation.segment_lungs_fallback(np.zeros((4, 8, 8), np.float32)).sum()) == 0,
          "无空气体积返回全零")

    # 【降级失败必须冒泡到守卫】此前本函数 except Exception → 返回全零蒙版，于是
    # ai_engine._run 的顶层守卫永远收不到异常：它 emit 的是 finished(全零)，界面显示
    # 「检出 0 个器官」——正是那道守卫的 docstring 声称已杜绝的「把失败谎报成成功」。
    # 这里直接断言纯函数会抛：吞异常一旦回归，此处立刻失败。
    import scipy.ndimage as _ndi
    _orig_label = _ndi.label
    _ndi.label = lambda *a, **k: (_ for _ in ()).throw(MemoryError("注入：连通域 OOM"))
    try:
        raised = False
        try:
            segmentation.segment_lungs_fallback(vol)
        except MemoryError:
            raised = True
        check(raised, "内部失败时向上抛异常（而非吞成全零蒙版交给 UI）")
    finally:
        _ndi.label = _orig_label


def test_mpr_geometry(check):
    """MPR 坐标几何纯函数直接单测——纯整数/数组运算，无 Qt / MedicalViewer。"""
    print("[MPR 坐标几何纯函数 mpr_geometry]")
    import mpr_geometry as g
    from constants import AXIAL, CORONAL, SAGITTAL
    shape = (40, 200, 300)   # (Z, Y, X)
    cur = (10, 20, 30)       # (z, y, x)
    check(g.hover_to_voxel(AXIAL, 50, 60, cur, shape) == (10, 60, 50), "Axial 悬停 (px,py)->(x,y)，z 不变")
    check(g.hover_to_voxel(CORONAL, 50, 15, cur, shape) == (24, 20, 50),
          "Coronal 上方从 superior slice 映射：z=Z-1-py")
    check(g.hover_to_voxel(SAGITTAL, 70, 15, cur, shape) == (24, 70, 30),
          "Sagittal 上方从 superior slice 映射：z=Z-1-py")
    check(g.hover_to_voxel(AXIAL, 999, 999, cur, shape) == (10, 199, 299), "越界裁剪到体积上界")
    check(g.hover_to_voxel(AXIAL, -5, -5, cur, shape) == (10, 0, 0), "负坐标裁剪到 0")
    check(g.voxel_to_crosshair(AXIAL, 10, 20, 30, shape) == (30, 20), "Axial 十字线 (x,y)")
    check(g.voxel_to_crosshair(CORONAL, 10, 20, 30, shape) == (30, 29),
          "Coronal 十字线 z 映射到上 S / 下 I 的 screen y")
    check(g.voxel_to_crosshair(SAGITTAL, 10, 20, 30, shape) == (20, 29),
          "Sagittal 十字线 z 映射到上 S / 下 I 的 screen y")
    check(g.nearest_slice([0, 5, 10, 15, 20], 12) == 2, "最近解剖切片 = 索引2 (z=10)")
    check(g.nearest_slice([0, 5, 10, 15, 20], 100) == 4, "超出范围取最末切片")


def test_mask_cache_guard(check):
    """分割蒙版磁盘缓存的恢复守卫纯函数直接单测——无 Qt / 真实数据。

    缓存按 PatientID 命名，只比 shape 会把同一患者另一序列（随访/复扫，常同为 512²）
    的蒙版静默套到当前序列上，器官定量随之给出错误体积。故必须同时匹配 UID、shape 和
    geometry/order fingerprint；legacy cache 缺 fingerprint 时 fail closed。"""
    print("[分割蒙版缓存守卫纯函数 annotation_lab.mask_cache_matches]")
    import annotation_lab as al
    shp, fp_a, fp_b = (233, 512, 512), "a" * 64, "b" * 64
    try:
        ok, why = al.mask_cache_matches("1.2.840.A", shp, fp_a,
                                        "1.2.840.A", shp, fp_a)
    except TypeError:
        ok, why = False, "旧接口尚未接收 fingerprint"
    check(ok and why == "", "同 UID/shape/fingerprint → 恢复缓存")
    if ok:
        ok, why = al.mask_cache_matches("1.2.840.A", shp, fp_a,
                                        "1.2.840.A", shp, fp_b)
        check(not ok and "fingerprint" in why.lower(),
              "同 UID/shape 但 slice-order fingerprint 不同 → 拒绝")
        ok, why = al.mask_cache_matches("1.2.840.A", shp, "",
                                        "1.2.840.A", shp, fp_a)
        check(not ok and "fingerprint" in why.lower(),
              "legacy cache 缺 fingerprint → 默认拒绝，不凭用户确认猜测")
        ok, why = al.mask_cache_matches("1.2.840.A", shp, fp_a,
                                        "1.2.840.B", shp, fp_a)
        check(not ok and "SeriesInstanceUID" in why,
              "同患者另一序列（shape 相同、UID 不同）→ 拒绝")
        ok, why = al.mask_cache_matches("1.2.840.A", (233, 512, 512), fp_a,
                                        "1.2.840.A", (200, 512, 512), fp_a)
        check(not ok and "shape" in why, "shape 不匹配 → 拒绝")

    # 轴向契约是独立的一道守卫：AI 左右/前后方向修复前落盘的蒙版在面内两轴上镜像，
    # 而它的 UID、shape 与 geometry fingerprint 三项都不会因此改变，上面那组守卫
    # 全部会放行它。故必须单独记录契约并判定。
    ok, why = al.mask_axis_contract_ok(al.MASK_AXIS_CONTRACT)
    check(ok and why == "", "轴向契约一致 → 允许恢复")
    ok, why = al.mask_axis_contract_ok("")
    check(not ok and "契约" in why,
          "缓存未记录轴向契约（方向修复前的产物）→ fail closed")
    ok, why = al.mask_axis_contract_ok(None)
    check(not ok, "轴向契约为 None → fail closed")
    ok, why = al.mask_axis_contract_ok("dicom-cols-left/v1")
    check(not ok and "契约不同" in why, "轴向契约版本不同 → 拒绝")
    check(al.MASK_AXIS_CONTRACT, "轴向契约常量非空，可写入 npz 并回读")


def test_geometry_fingerprint_contract(check):
    """cache/annotation fingerprint 必须稳定绑定有序 SOP、geometry 与 volume shape。"""
    print("[cache geometry/order fingerprint：deterministic SHA-256]")
    from types import SimpleNamespace

    import dicom_geometry as dg

    def one(sop, z):
        return SimpleNamespace(
            SOPInstanceUID=sop,
            SeriesInstanceUID="1.2.3",
            ImageOrientationPatient=(1, 0, 0, 0, 1, 0),
            ImagePositionPatient=(0, 0, z),
            PixelSpacing=(0.7, 0.9),
        )

    fn = getattr(dg, 'series_fingerprint', None)
    check(callable(fn), "geometry 模块提供 deterministic series_fingerprint")
    if callable(fn):
        a = [one("1.2.3.1", 0), one("1.2.3.2", 1), one("1.2.3.3", 2)]
        same = [one("1.2.3.1", 0), one("1.2.3.2", 1), one("1.2.3.3", 2)]
        reordered_identity = [one("1.2.3.2", 0), one("1.2.3.1", 1), one("1.2.3.3", 2)]
        fp = fn(a, (3, 8, 9))
        check(fp == fn(same, (3, 8, 9)) and len(fp) == 64
              and all(c in "0123456789abcdef" for c in fp),
              "相同输入跨对象得到同一 64-char SHA-256")
        check(fp != fn(reordered_identity, (3, 8, 9)),
              "同 UID/shape 但 SOP→slice 绑定改变时 fingerprint 改变")
        check(fp != fn(a, (3, 9, 8)), "volume shape 改变时 fingerprint 改变")
        # 【为什么必须逐项单独变异几何】上面三条只动 SOP 顺序与 volume shape。把
        # iop/ipp/pixel_spacing 整体从 payload 里删掉（几何指纹完全失效），这三条
        # **依然全部通过**——实测确认。而 fingerprint 存在的理由恰恰是「同一序列
        # 几何改变时 UID 与 shape 可以完全不变」，那一半此前零覆盖。故三个几何字段
        # 各自单独变一次，且必须各自都能改变 fingerprint；合并成一次变异不行，那样
        # 只要任一字段仍在 payload 里就能过。
        z_respaced = [one("1.2.3.1", 0), one("1.2.3.2", 2), one("1.2.3.3", 4)]
        check(fp != fn(z_respaced, (3, 8, 9)),
              "仅 IPP 改变（z 间距 1→2mm，SOP 顺序与 shape 不变）→ fingerprint 改变")
        coronal = [SimpleNamespace(SOPInstanceUID=d.SOPInstanceUID,
                                   SeriesInstanceUID=d.SeriesInstanceUID,
                                   ImageOrientationPatient=(1, 0, 0, 0, 0, -1),
                                   ImagePositionPatient=d.ImagePositionPatient,
                                   PixelSpacing=d.PixelSpacing) for d in a]
        check(fp != fn(coronal, (3, 8, 9)),
              "仅 IOP 改变（轴位→冠状，SOP 顺序与 shape 不变）→ fingerprint 改变")
        respaced = [SimpleNamespace(SOPInstanceUID=d.SOPInstanceUID,
                                    SeriesInstanceUID=d.SeriesInstanceUID,
                                    ImageOrientationPatient=d.ImageOrientationPatient,
                                    ImagePositionPatient=d.ImagePositionPatient,
                                    PixelSpacing=(1.0, 1.0)) for d in a]
        check(fp != fn(respaced, (3, 8, 9)),
              "仅 PixelSpacing 改变（0.7×0.9→1.0×1.0，其余不变）→ fingerprint 改变")


def test_spacing_resample(check):
    """nnU-Net 的 spacing 重采样契约：该做时做、不该做时不做、做完必须回到原网格。

    实测依据（experiments/seg_spacing.py）：spacing 偏离训练值一倍即掉 13% Dice，
    故这一步不是可选优化。三条不做的路径各有理由，也一并钉住：
    spacing 未知（猜不得）、已足够接近（插值反而有损）、放大后会 OOM（宁可失配也别崩）。
    用假 session 顶替 ONNX，不加载 119MB 权重。
    """
    print("[spacing 重采样（nnU-Net 推理契约）]")
    import ai_engine
    saved = ai_engine._get_session

    class _Fake:
        def get_inputs(self):
            return [type('I', (), {'name': 'x'})()]

        def run(self, _, feed):
            b = feed['x']
            o = np.zeros((1, 25, b.shape[2], b.shape[3], b.shape[4]), np.float32)
            o[0, 5] = 40.0
            return [o]

    ai_engine._get_session = lambda p: _Fake()
    try:
        Z, H, W = 40, 60, 60
        vol = np.full((Z, H, W), -500.0, np.float32)

        def make(sp):
            e = ai_engine.AutoAIEngineThread(vol, lambda *a: None, spacing=sp)
            return e, e._plan_resample()

        # 决策层：三条「不做」的路径
        check(make(None)[1] is None, "spacing 未知 → 不重采样（不基于猜测做插值）")
        check(make((1.5, 1.52, 1.48))[1] is None, "已在 1.5mm 的 5% 内 → 不重采样（免去无谓插值损失）")
        check(make((0.0, 1.0, 1.0))[1] is None, "spacing 含非法值 → 不重采样")
        # 上限保护：直接把阈值临时压到测试体积之下，测的是判定逻辑本身而非某个具体数值。
        # 真实场景中它很少触发——重采样到固定 1.5mm 后体素数只由扫描 FOV 决定
        # （胸腹 CT 约 400mm³ → 恒约 19M），与原始 spacing 无关；能超限的是全身长扫描。
        sv = ai_engine._MAX_RESAMPLED_VOXELS
        ai_engine._MAX_RESAMPLED_VOXELS = 1000
        try:
            check(make((3.0, 3.0, 3.0))[1] is None, "放大后超出体素上限 → 跳过重采样而不是 OOM")
        finally:
            ai_engine._MAX_RESAMPLED_VOXELS = sv

        # RIDER 的真实几何：0.712891mm in-plane / 1.25mm 层厚，应当触发且是缩小
        e, plan = make((1.25, 0.712891, 0.712891))
        check(plan is not None, "RIDER 几何触发重采样")
        f, shp = plan
        check(int(np.prod(shp)) < Z * H * W,
              f"细 spacing 重采样是缩小：{Z*H*W} → {int(np.prod(shp))} 体素（更快更省内存）")
        exp_h = round(H * 0.712891 / 1.5)
        check(shp[1] == exp_h, f"缩放按物理尺寸算（H {H}→{shp[1]}，期望 {exp_h}）")

        # 端到端：输出必须回到原网格，否则回调的 shape 校验会丢弃整次推理
        e._run_body()
        check(e.confidence is not None and e.confidence.shape == (Z, H, W),
              f"置信度回到原网格 {None if e.confidence is None else e.confidence.shape}")
        check(e.resampled_from is not None and e.resampled_from[0] == (Z, H, W),
              "引擎记录了本次确实做过重采样，供 UI 如实告知")

        got = {}
        e2 = ai_engine.AutoAIEngineThread(vol, lambda m, t: got.update(mask=m),
                                          spacing=(1.25, 0.712891, 0.712891))
        e2._run_body()
        m = got.get('mask')
        check(m is not None and m.shape == (Z, H, W),
              f"标签图回到原网格 {None if m is None else m.shape}")
        check(m is not None and bool((m == 5).all()), "标签值在往返缩放中未被插值破坏")

        # 代价必须可见：边界在 1.5mm 网格上决定，映射回细分辨率后是阶梯状。
        # 用一个球形结构实测台阶长度，钉住「这不是纯赚」这个事实。
        class _Ball:
            def get_inputs(self):
                return [type('I', (), {'name': 'x'})()]

            def run(self, _, feed):
                b = feed['x']
                d, h, w = b.shape[2], b.shape[3], b.shape[4]
                zz, yy, xx = np.ogrid[:d, :h, :w]
                ball = ((zz - d / 2) ** 2 + (yy - h / 2) ** 2 + (xx - w / 2) ** 2) < (min(d, h, w) / 3) ** 2
                o = np.zeros((1, 25, d, h, w), np.float32)
                o[0, 0] = 10.0; o[0, 5][ball] = 40.0
                return [o]

        ai_engine._get_session = lambda p: _Ball()
        got2 = {}
        e3 = ai_engine.AutoAIEngineThread(vol, lambda m_, t: got2.update(m=m_),
                                          spacing=(0.75, 0.75, 0.75))   # 缩放正好 2 倍
        e3._run_body()
        mm = got2['m']
        mid = mm[mm.shape[0] // 2]
        rows = np.where((mid == 5).any(1))[0]
        if len(rows) > 3:
            firsts = [np.where(mid[r] == 5)[0][0] for r in rows]
            from itertools import groupby
            plateau = float(np.median([len(list(g)) for _, g in groupby(firsts)]))
            check(plateau >= 1.5,
                  f"边界按重采样网格量化，台阶中位 {plateau:.1f} 像素（2× 缩放 → 预期约 2）")
    finally:
        ai_engine._get_session = saved


def test_phantom(check):
    """内置 Shepp-Logan 模体：解析生成的正确性，以及与 skimage 参考实现的结构一致性。

    钉住取的是 **Toft 修订版**而非 1974 原版——原版病灶对比度仅 0.01，几乎不可见，
    且研究一（recon_study.py）用的就是 skimage 的修订版；两边若各用一版，
    实验室与实验报出的 RMSE / 对比度数字不可比。
    """
    print("[内置 Shepp-Logan 模体]")
    import recon as R
    for n in (32, 64, 128, 256):
        p = R.shepp_logan(n)
        check(p.shape == (n, n) and p.dtype == np.float32, f"n={n}: 形状/类型 {p.shape} {p.dtype}")
        check(0.0 <= float(p.min()) and float(p.max()) <= 1.0,
              f"n={n}: 值域 [{p.min():.2f}, {p.max():.2f}] ⊂ [0,1]，与切片归一化同口径")
        # 圆形掩码：四角必须为 0，否则误差图会在角落显示虚假大误差
        check(float(p[0, 0]) == 0.0 and float(p[0, -1]) == 0.0 and float(p[-1, -1]) == 0.0,
              f"n={n}: 圆掩码已施加（四角为 0）")
    try:
        R.shepp_logan(1)
        check(False, "尺寸过小时应抛 ValueError")
    except ValueError:
        check(True, "尺寸过小时抛 ValueError 而非产出畸形数组")

    p = R.shepp_logan(256)
    lv = np.unique(np.round(p[p > 0], 3))
    has = lambda x: bool(np.isclose(lv, x, atol=2e-3).any())  # noqa: E731  float32 尾数，需容差
    # 修订版的净灰度：脑实质 0.2、病灶 0.3、颅骨 1.0（0.1/0.4 为病灶与外圈的叠加处）
    check(has(1.0) and has(0.2) and has(0.3),
          f"呈现修订版灰度层级 {[round(float(x), 3) for x in lv]}")
    check(not has(0.02), "不是 1974 原版的 0.02 低对比度（那一版肉眼近乎不可见）")

    try:
        from scipy import ndimage as _nd
        from skimage.data import shepp_logan_phantom
        ref = _nd.zoom(shepp_logan_phantom().astype(np.float32), 256 / 400, order=1)
        ref = np.clip(ref, 0, 1) * R._circle_mask(256)
        a, b = p - p.mean(), ref - ref.mean()
        ncc = float((a * b).sum() / np.sqrt((a * a).sum() * (b * b).sum()))
        # 剩余差异来自参考实现是 400² 位图再插值，本实现为解析生成（边界更锐）
        check(ncc > 0.94, f"与 skimage 参考的归一化互相关 NCC={ncc:.4f} > 0.94")
    except ImportError:
        # 【跳过不计为 PASS】check(True) 会把「没跑」记成一条通过，而 PASS 数是对外
        # 公布的证据。scikit-image 是 requirements.txt 锁定的产品依赖，缺席属环境异常
        # 而非正常分支，故只打印、不计数（同 test_dl_recon_guard 的处理）。
        print("    skimage 参考不可用（scikit-image 已在 requirements 锁定，缺席属异常），"
              "本轮跳过互相关比对")


def test_confidence_map(check):
    """置信度：softmax 最大类概率的正确性、量化误差、以及数学降级路径必须为 None。

    用手工构造的 logits 验证数值，不加载 organs.onnx、不跑真实推理。
    钉住的契约：给了 conf 才有 conf 列，没给则该键必须缺席——数学降级没有概率输出，
    此处若填一个默认值，下游会把它当成模型的置信度。
    """
    print("[逐体素置信度 softmax max-prob]")
    import quantify

    # 手工 logits：三个体素分别是「极确信」「两类难分」「均匀不确信」
    n_cls = 25
    lg = np.zeros((n_cls, 1, 1, 3), np.float32)
    lg[3, 0, 0, 0] = 50.0                       # 一类独大 → prob≈1
    lg[3, 0, 0, 1] = lg[7, 0, 0, 1] = 10.0      # 两类持平 → prob≈0.5
    # 第三个体素全 0 → 25 类均匀 → prob=1/25=0.04

    # 与 ai_engine 中完全一致的算法（in-place 减 max 再 exp，max-prob = 1/Σ）
    o = lg.copy()
    o -= o.max(0, keepdims=True)
    np.exp(o, out=o)
    conf = 1.0 / o.sum(0)
    exp = [1.0, 0.5, 1.0 / n_cls]
    for k, want in enumerate(exp):
        check(abs(float(conf[0, 0, k]) - want) < 1e-3,
              f"体素{k} max-prob={float(conf[0, 0, k]):.4f}（期望 {want:.4f}）")
    check(float(conf.min()) > 0 and float(conf.max()) <= 1.0 + 1e-6,
          "置信度落在 (0, 1] 内")

    u8 = (conf * 255.0).astype(np.uint8)
    back = u8.astype(np.float32) / 255.0
    check(float(np.abs(back - conf).max()) <= 1.0 / 255.0,
          f"uint8 量化误差 ≤ 1/255（实测 {float(np.abs(back - conf).max()):.5f}）")

    # 定量表：给了 conf 才有列，没给必须缺席
    vol = np.full((2, 4, 4), 50.0, np.float32)
    mk = np.zeros((2, 4, 4), np.uint8); mk[0, :2, :2] = 5
    cf = np.full((2, 4, 4), 204, np.uint8)       # 204/255 = 0.8
    names = {5: ("肝", "Liver")}
    r_no = quantify.compute_organ_stats(vol, mk, (1, 1, 1), names)
    r_yes = quantify.compute_organ_stats(vol, mk, (1, 1, 1), names, cf)
    check('mean_conf' not in r_no[0], "不传 conf：定量行里没有 mean_conf 键")
    check('mean_conf' in r_yes[0] and abs(r_yes[0]['mean_conf'] - 0.8) < 1e-2,
          f"传了 conf：mean_conf={r_yes[0].get('mean_conf', float('nan')):.3f}（期望 0.800）")
    # 形状不符必须被拒，而不是崩或算出错位的数
    r_bad = quantify.compute_organ_stats(vol, mk, (1, 1, 1), names, np.zeros((3, 4, 4), np.uint8))
    check('mean_conf' not in r_bad[0], "conf 形状不符时该列缺席，不静默错位")

    # conf==0 是「无模型置信度」哨兵（手动追踪 / 画笔改过的体素）。
    # 审计发现的真实缺陷：手动追踪层曾被报出 conf=0.80——那其实是模型对该处
    # 【原本那个器官】的置信度，与用户手画的东西毫无关系。
    from constants import MANUAL_TRACK_LABEL as MTL
    mk2 = np.zeros((2, 4, 4), np.uint8); mk2[0, :2, :2] = 5; mk2[1, :2, :2] = MTL
    cf2 = np.full((2, 4, 4), 204, np.uint8); cf2[1, :2, :2] = 0
    nm2 = {5: ("肝", "Liver"), MTL: ("手动追踪", "Manual")}
    r2 = {r['id']: r for r in quantify.compute_organ_stats(vol, mk2, (1, 1, 1), nm2, cf2)}
    check('mean_conf' not in r2[MTL], "手动追踪层不报置信度（模型对它没有判断）")
    check('mean_conf' in r2[5], "同一蒙版里的模型器官照常报置信度")

    mk3 = np.zeros((2, 4, 4), np.uint8); mk3[0] = 5
    cf3 = np.full((2, 4, 4), 204, np.uint8); cf3[0, :2, :] = 0    # 一半被画笔改过
    r3 = quantify.compute_organ_stats(vol, mk3, (1, 1, 1), {5: ("肝", "Liver")}, cf3)[0]
    check(abs(r3['conf_cover'] - 0.5) < 1e-6,
          f"conf_cover 报出模型判定体素占比（{r3['conf_cover']:.2f}，期望 0.50）")
    check(abs(r3['mean_conf'] - 0.8) < 1e-2, "均值只统计模型体素，不被哨兵 0 拉低")

    # 端到端跑一遍引擎的滑窗路径：用假 session 顶替 ONNX，不加载 119MB 权重。
    # 重点验证 in-place 改写 out 不炸（真实 ORT 输出实测 writeable=True，此处用可写数组同构）
    import ai_engine
    saved = ai_engine._get_session
    Z, H, W = 40, 30, 20                     # 非 32 倍数，同时覆盖 z/y/x 三个方向的 pad

    class _FakeSess:
        def get_inputs(self):
            return [type('I', (), {'name': 'input_image'})()]

        def run(self, _, feed):
            b = feed['input_image']
            d, h, w = b.shape[2], b.shape[3], b.shape[4]
            o = np.zeros((1, n_cls, d, h, w), np.float32)
            # 沿 x 铺三种已知的 softmax 情形，让引擎的置信度公式被真正钉住：
            # 处处 label 5 胜出（保持既有 argmax 断言成立），但胜出幅度不同。
            #   x%3==0 一类独大  -> max-prob≈1.0
            #   x%3==1 与 7 号并列 -> max-prob=0.5（并列时 argmax 取小者，仍是 5）
            #   x%3==2 幅度趋零   -> max-prob≈1/25=0.04
            o[0, 5, :, :, 0::3] = 40.0
            o[0, 5, :, :, 1::3] = 40.0
            o[0, 7, :, :, 1::3] = 40.0
            o[0, 5, :, :, 2::3] = 1e-6
            return [o]

    ai_engine._get_session = lambda p: _FakeSess()
    try:
        eng = ai_engine.AutoAIEngineThread(np.zeros((Z, H, W), np.float32), lambda *a: None)
        seg = eng._run_onnx_multiorgan(np.zeros((Z, H, W), np.float32))
        check(seg is not None and seg.shape == (Z, H, W), f"滑窗输出形状 {None if seg is None else seg.shape}")
        check(eng.confidence is not None and eng.confidence.shape == (Z, H, W),
              "引擎把 confidence 作为实例属性带出，形状与标签图一致")
        check(eng.confidence.dtype == np.uint8, f"confidence 为 uint8（{eng.confidence.dtype}）")
        # 三档取值直接断言引擎产出的 uint8，而不是测试自己再算一遍 softmax。
        # 旧版在测试里复刻了 `1.0 / out.sum(0)`，于是把 ai_engine 的公式改成
        # `1.0 / out.sum(0) ** 2` 时全部 495 项仍然通过——形同虚设。
        got = [int(eng.confidence[Z // 2, H // 2, x]) for x in (0, 1, 2)]
        want = [255, 127, 10]                # 一类独大 / 二类并列 / 均匀
        check(got == want,
              f"置信度三档与 softmax max-prob 一致：实得 {got}，期望 {want}"
              "（1.0 / 0.5 / 0.04 量化到 uint8）")
        check(int(eng.confidence.max()) == 255 and int(eng.confidence.min()) >= 1,
              f"置信度落在 [1,255]，0 留作哨兵（min={int(eng.confidence.min())}）")
        check(bool((seg == 5).all()), "标签图取到 argmax 所指类别")
    finally:
        ai_engine._get_session = saved


def main_run(argv=None):
    """Run this module without Qt and report assertion totals through one callback."""
    import argparse

    parser = argparse.ArgumentParser()
    parser.parse_args(argv)
    checks = []
    failures = []

    def check(condition, label):
        passed = bool(condition)
        checks.append(passed)
        print(('  PASS ' if passed else '  FAIL ') + label)
        if not passed:
            failures.append(label)

    test_sampling_density(check)
    test_patient_space_geometry_contract(check)
    test_raw_display_window_limits(check)
    test_ct_preview_rescale_contract(check)
    test_dl_recon_guard(check)
    test_recon_numerics(check)
    test_asdpocs_numerics(check)
    test_recon_pipeline_helpers(check)
    test_quantify_high_label(check)
    test_quantify(check)
    test_mesh3d(check)
    test_projection(check)
    test_registration(check)
    test_followup(check)
    test_lung_fallback(check)
    test_mpr_geometry(check)
    test_mask_cache_guard(check)
    test_geometry_fingerprint_contract(check)
    test_spacing_resample(check)
    test_phantom(check)
    test_confidence_map(check)
    total, passed = len(checks), sum(checks)
    print(f"\nCHECKS total={total} passed={passed} failed={total - passed}")
    print("全部通过" if not failures else f"{len(failures)} 项失败: " + "; ".join(failures))
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main_run())
