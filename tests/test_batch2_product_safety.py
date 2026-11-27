"""第二批网格体积可用性和逐病灶绑定回归，使用合成数据与协议模型卡。"""
import hashlib
import tempfile
import unittest
from dataclasses import asdict, fields, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from pydicom.uid import MRImageStorage, generate_uid
from test_gui import _write_min_dcm

import mesh3d
import tumor_model_admission as admission
from annotation_state import AnnotationLayer
from study_data import read_series_directory


class MeshBoundaryTests(unittest.TestCase):
    def test_gui_includes_an_isolated_one_slice_component(self):
        from unittest.mock import Mock

        from PySide6.QtWidgets import QApplication

        from annotation_lab import AnnotationMixin

        app = QApplication.instance() or QApplication([])
        mask = np.zeros((48, 48, 48), np.uint8)
        mask[8:16, 8:16, 8:16] = 1
        viewer = SimpleNamespace(is_english=True, dicom_datasets=[object()], _mesh3d_ready=lambda: True,
                                 _selected_mesh_mask=lambda: (1, mask), _dcm_float=lambda *a, **kw: 1.0,
                                 _slice_spacing=lambda: 1.0, _show_mesh_dialog=Mock())

        def measure():
            AnnotationMixin.show_mesh3d(viewer)
            return viewer._show_mesh_dialog.call_args.args[-1]

        cube = measure()['volume_mm3']
        mask[33, 4:44, 4:44] = 1
        self.assertGreater(measure()['volume_mm3'] - cube, 1400)
        mask[33] = 0
        mask[0, 4:44, 4:44] = 1
        self.assertIsNone(measure()['volume_mm3'])
        app.processEvents()

    def test_settled_preview_and_export_use_separate_meshes(self):
        from unittest.mock import Mock

        from PySide6.QtWidgets import QApplication

        from workstation_ui.mesh_preview import MeshPreviewDialog

        app = QApplication.instance() or QApplication([])
        z, y, x = np.ogrid[-48:96, -48:96, -48:96]
        mask = (x*x + y*y + z*z < 39**2).astype(np.uint8)
        mask[117:120, 117:120, 117:120] = 1
        vertices, faces = mesh3d.extract_surface(mask, 1, (1, 1, 1), step=1, decimate_grid=0)
        export = Mock()
        with patch.object(mesh3d, 'render_mesh', wraps=mesh3d.render_mesh) as render:
            dialog = MeshPreviewDialog(vertices, faces, mesh3d.mesh_shape_stats(vertices, faces),
                                       name='target', rgb=(255, 0, 0), english=True, export_callback=export, style='')
            try:
                self.assertLess(len(render.call_args.args[1]), len(faces))
                self.assertGreater(len(render.call_args.args[1]), len(dialog.drag_faces))
                complete_small = np.all(vertices[faces] > 110, axis=(1, 2)).sum()
                self.assertGreater(complete_small, 0)
                for points, triangles in ((dialog.drag_vertices, dialog.drag_faces),
                                          (dialog.preview_vertices, dialog.preview_faces)):
                    self.assertEqual(np.all(points[triangles] > 110, axis=(1, 2)).sum(), complete_small)
                dialog._export()
                self.assertIs(export.call_args.args[1], vertices)
                self.assertIs(export.call_args.args[2], faces)
            finally:
                dialog.close()
                app.processEvents()

    def test_preview_preserves_the_rendered_outline_of_a_thin_oblique_component(self):
        z, y, x = np.ogrid[:128, :128, :128]
        axis = (x + y + z) / 3
        rod = ((axis >= 12) & (axis <= 110) & ((x-axis)**2 + (y-axis)**2 + (z-axis)**2 < 1.8**2))
        sphere = (x-28)**2 + (y-91)**2 + (z-28)**2 < 18**2
        verts, faces = mesh3d.extract_surface((rod | sphere).astype(np.uint8), 1, (1, 1, 1),
                                              step=1, decimate_grid=0)
        components = mesh3d.surface_components(len(verts), faces)

        def rod_outline(vertices, triangles):
            centre = vertices[triangles].mean(axis=1)
            on_rod = np.ptp(centre, axis=1) < 6
            return mesh3d.render_mesh(vertices, triangles[on_rod], size=180, azimuth=90, elevation=0)[..., 3] > 0

        full = rod_outline(verts, faces)
        self.assertGreater(full.sum(), 1000)
        for grid in (16, 32):
            preview, reduced = mesh3d.decimate_vertex_clustering(verts, faces, grid, components=components)
            self.assertLess(len(reduced), len(faces))
            drawn = rod_outline(preview, reduced)
            self.assertGreaterEqual((drawn & full).sum() / (drawn | full).sum(), 0.90)

    def test_spacing_experiment_produces_two_finite_rows(self):
        import csv

        from experiments import mesh_spacing_effect

        with tempfile.TemporaryDirectory() as directory, patch.object(mesh_spacing_effect, 'RESULTS', directory):
            self.assertEqual(mesh_spacing_effect.main(), 0)
            with (Path(directory) / 'mesh_spacing_effect_full_grid.csv').open(encoding='utf-8-sig') as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual([r['path'] for r in rows], ['native', 'via_1.5mm_roundtrip'])
            for row in rows:
                self.assertGreater(float(row['volume_mm3']), 0)
                self.assertTrue(all(np.isfinite(float(v)) for k, v in row.items() if k != 'path'))

    def test_cropped_mask_never_has_enclosed_volume(self):
        mask = np.zeros((12, 14, 16), np.uint8)
        mask[:7, 3:11, 4:12] = 1
        vertices, faces = mesh3d.extract_surface(mask, 1, (2, 3, 4), step=1, smooth=0, decimate_grid=0)
        for offset in ((0, 0, 0), (25, -40, 70), (10000, 20000, -30000)):
            stats = mesh3d.mesh_shape_stats(vertices.astype(float) + offset, faces)
            self.assertIsNone(stats['volume_mm3'])
            self.assertIsNone(stats['sphericity'])
            self.assertFalse(stats['volume_available'])
            self.assertGreater(stats['boundary_edges'], 0)
            self.assertGreater(stats['surface_area_mm2'], 0)

    def test_closed_mesh_translation_spacing_and_winding(self):
        vertices = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]], float)
        faces = np.array([[0, 2, 1], [0, 1, 3], [0, 3, 2], [1, 2, 3]])
        for scale in ((1, 1, 1), (2, 3, 4)):
            expected = np.prod(scale) / 6
            for shift in ((0, 0, 0), (1e8, -2e8, 3e8)):
                for orientation in (faces, faces[:, ::-1]):
                    stats = mesh3d.mesh_shape_stats(vertices * scale + shift, orientation)
                    self.assertAlmostEqual(stats['volume_mm3'], expected, places=8)
                    self.assertTrue(stats['volume_available'])
                    self.assertEqual(stats['mesh_status'], 'closed')

    def test_all_six_cropped_boundaries_remain_unavailable(self):
        for axis in range(3):
            for high in (False, True):
                with self.subTest(axis=axis, high=high):
                    mask = np.zeros((12, 12, 12), np.uint8)
                    selection = [slice(3, 9)] * 3
                    selection[axis] = slice(6, 12) if high else slice(0, 6)
                    mask[tuple(selection)] = 1
                    stats = mesh3d.mesh_shape_stats(*mesh3d.extract_surface(
                        mask, 1, (0.5, 1.5, 2), step=1, smooth=0, decimate_grid=0))
                    self.assertFalse(stats['volume_available'])
                    self.assertIsNone(stats['volume_mm3'])
                    self.assertGreater(stats['boundary_edges'], 0)

    def test_nonmanifold_or_inconsistently_oriented_mesh_is_unavailable(self):
        vertices = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]], float)
        faces = np.array([[0, 2, 1], [0, 1, 3], [0, 3, 2], [1, 2, 3]])
        wrong_winding = faces.copy()
        wrong_winding[0] = wrong_winding[0, ::-1]
        for invalid in (wrong_winding, np.vstack([faces, faces[0]])):
            stats = mesh3d.mesh_shape_stats(vertices, invalid)
            self.assertFalse(stats['volume_available'])
            self.assertIsNone(stats['volume_mm3'])

    def test_actual_rotation_test_rejects_severe_face_loss(self):
        import test_gui
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        original = mesh3d.decimate_vertex_clustering

        def lose_faces(vertices, faces, grid=48):
            v, f = original(vertices, faces, grid=grid)
            return (v, f[::20]) if grid == 16 else (v, f)

        def assert_check(condition, label):
            self.assertTrue(condition, label)

        with patch.object(test_gui, 'check', side_effect=assert_check):
            with patch.object(mesh3d, 'decimate_vertex_clustering', side_effect=lose_faces):
                with self.assertRaisesRegex(AssertionError, '粗网格实际渲染轮廓'):
                    test_gui.test_mesh_view(app)

    def test_actual_rotation_test_rejects_flattened_drag_mesh(self):
        import test_gui
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        original = mesh3d.decimate_vertex_clustering

        def flatten(vertices, faces, grid=48):
            v, f = original(vertices, faces, grid=grid)
            if grid == 16:
                v = v.copy()
                center = v[:, 0].mean()
                v[:, 0] = center + (v[:, 0] - center) * 0.2
            return v, f

        def assert_check(condition, label):
            self.assertTrue(condition, label)

        with patch.object(test_gui, 'check', side_effect=assert_check):
            with patch.object(mesh3d, 'decimate_vertex_clustering', side_effect=flatten):
                with self.assertRaisesRegex(AssertionError, '粗网格三轴包围尺寸偏差'):
                    test_gui.test_mesh_view(app)

    def test_extraction_preserves_solid_shell_signs_and_subtracts_cavities(self):
        from scipy import sparse

        z, y, x = np.ogrid[:64, :64, :72]
        disjoint = ((z-18)**2 + (y-19)**2 + (x-20)**2 <= 10**2)
        disjoint |= ((z-44)**2 + (y-44)**2 + (x-50)**2 <= 8**2)
        radius = (z-32)**2 + (y-32)**2 + (x-36)**2
        hollow = (radius <= 16**2) & (radius >= 8**2)
        spacing = (0.75, 1.25, 2.0)
        for name, binary in (('disjoint', disjoint), ('hollow', hollow)):
            for step in (1, 2):
                for smooth, grid in ((0, 0), (10, 0), (10, 32), (10, 16)):
                    with self.subTest(shape=name, step=step, smooth=smooth, grid=grid):
                        vertices, faces = mesh3d.extract_surface(binary.astype(np.uint8), 1, spacing,
                                                                  step=step, smooth=smooth, decimate_grid=grid)
                        edge = np.concatenate((faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]))
                        graph = sparse.coo_matrix((np.ones(len(edge)), (edge[:, 0], edge[:, 1])),
                                                  shape=(len(vertices), len(vertices))).tocsr()
                        _, components = sparse.csgraph.connected_components(graph, directed=False)
                        tri = vertices.astype(float)[faces] - vertices.astype(float).mean(axis=0)
                        signed_faces = np.einsum('ij,ij->i', tri[:, 0], np.cross(tri[:, 1], tri[:, 2])) / 6
                        shell_ids = components[faces[:, 0]]
                        signed = np.bincount(shell_ids, weights=signed_faces)
                        signed = signed[np.unique(shell_ids)]
                        self.assertEqual(len(signed), 2)
                        if name == 'disjoint':
                            self.assertEqual(np.sign(signed[0]), np.sign(signed[1]))
                            expected = np.abs(signed).sum()
                        else:
                            self.assertNotEqual(np.sign(signed[0]), np.sign(signed[1]))
                            expected = abs(abs(signed[0]) - abs(signed[1]))
                        stats = mesh3d.mesh_shape_stats(vertices, faces)
                        if stats['volume_available']:
                            self.assertAlmostEqual(stats['volume_mm3'], expected, places=6)
                            voxels_mm3 = binary.sum() * np.prod(spacing)
                            self.assertLess(abs(stats['volume_mm3'] / voxels_mm3 - 1), 0.10)
                        else:
                            self.assertIsNone(stats['volume_mm3'])
                        if grid == 0:
                            self.assertTrue(stats['volume_available'])
                        print('shell-check', name, step, smooth, grid, stats['mesh_status'],
                              'signed-components', np.round(signed, 3).tolist())

    def test_gui_boundary_surface_displays_unavailability(self):
        from PySide6.QtWidgets import QApplication, QLabel

        import main
        from workstation_ui.mesh_preview import MeshPreviewDialog

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / 'dicom'
            data.mkdir()
            series, study = generate_uid(), generate_uid()
            for z in range(10):
                _write_min_dcm(str(data / f'{z}.dcm'), (12, 12), series, z * 4, z + 1,
                               study_uid=study, pixel_spacing=(2, 3))
            viewer = main.MedicalViewer(project_dir=str(root / 'projects'), autosave=False)
            viewer._kickoff_ai = lambda: None
            try:
                viewer.load_data(str(data))
                mask = np.zeros(viewer.volume_hu.shape, np.uint8)
                mask[:6, 2:10, 2:10] = 255
                viewer.cb_layers.setCurrentIndex(viewer.cb_layers.findData('working-manual'))
                viewer.study_document.edit_mask(series, np.flatnonzero(mask), 255, layer_id='working-manual')
                viewer._sync_committed_edit()
                viewer.cb_paint_target.setCurrentIndex(viewer.cb_paint_target.findData(255))
                with patch.object(viewer, '_show_mesh_dialog') as show:
                    viewer.show_mesh3d()
                show.assert_called_once()
                _, vertices, faces, stats = show.call_args.args
                self.assertTrue(stats['mask_touches_boundary'])
                self.assertFalse(stats['volume_available'])
                for english, unavailable in ((True, 'unavailable'), (False, '不可用')):
                    dialog = MeshPreviewDialog(vertices, faces, stats, name='lesion', rgb=(255, 0, 0),
                                               english=english, export_callback=lambda *args: None, style='')
                    try:
                        text = ' '.join(label.text() for label in dialog.findChildren(QLabel))
                        self.assertIn(unavailable, text)
                        self.assertNotIn('None', text)
                    finally:
                        dialog.close()
            finally:
                viewer.close()
                app.processEvents()


class LesionTypeBindingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        series, study = generate_uid(), generate_uid()
        for z in range(3):
            _write_min_dcm(str(root / f'{z}.dcm'), (8, 8), series, float(z), z + 1,
                           study_uid=study, modality='MR', sop_class_uid=MRImageStorage, slope=1, intercept=0)
        self.series = read_series_directory(str(root)).series[0]
        self.binding = admission.qualify_vs_t1_source(self.series).source_binding
        verified = {field.name: admission.EvidenceState.VERIFIED for field in fields(admission.VS_SEG_CARD)
                    if isinstance(getattr(admission.VS_SEG_CARD, field.name), admission.EvidenceState)}
        self.card = replace(admission.VS_SEG_CARD, **verified, automatic_execution=True, product_execution=True,
                            type_scope=admission.TypeOutputScope.PER_LESION_TUMOR_TYPE,
                            output_scope='per-lesion synthetic protocol classifier')
        mask = np.zeros(self.series.volume.shape, np.uint8)
        mask[1, 2:4, 2:4] = 1
        self.layer = AnnotationLayer('ai-lesion-a-v1', mask, kind='lesion', readonly=True, lesion_id='lesion-a',
                                     provenance={'source_binding': asdict(self.binding)})
        self.record = dict(result_identity=admission.RESULT_IDENTITY_LESION_TYPE_PREDICTION,
                           source_kind='lesion_roi_classifier', lesion_id=self.layer.lesion_id,
                           result_version=self.layer.layer_id,
                           mask_sha256=hashlib.sha256(mask.tobytes()).hexdigest(),
                           source_binding=asdict(self.binding), type_prediction='synthetic-type')

    def qualify(self, **changes):
        return admission.qualify_lesion_type_prediction(self.card, {**self.record, **changes},
                                                        series=self.series, layer=self.layer)

    def test_bound_normal_record_admitted_and_real_models_remain_closed(self):
        self.assertTrue(self.qualify().admitted)
        for card in (admission.VS_SEG_CARD, admission.BIOMEDPARSE_CARD):
            self.assertFalse(admission.qualify_lesion_type_prediction(
                card, self.record, series=self.series, layer=self.layer).admitted)

    def test_project_summary_binds_the_result_and_rechecks_offline_rows(self):
        from test_gui import _rewrite_project

        import project_store as store
        from study_data import StudyDocument

        doc = StudyDocument(self.series.study_uid)
        doc.attach_sources([self.series])
        sid = self.series.series_uid
        layers = doc.series[sid].layers
        self.layer.provenance.update(self.record, model_id=self.card.model_id, model_version=self.card.version)
        layers[self.layer.layer_id] = self.layer
        working = replace(self.layer, layer_id='working-manual', readonly=False,
                          provenance={'ai_version': self.layer.layer_id}, mask=self.layer.mask.copy())
        layers[working.layer_id] = working
        path = Path(self.temp.name) / 'result.miwproj'

        def statuses():
            store.save_project_snapshot(store.capture_project_snapshot(doc), path)
            loaded = store.load_project_snapshot(path)
            return {r['layer_id']: r['type_status'] for r in loaded.series[sid].statistics}

        self.assertEqual(statuses()[self.layer.layer_id], 'unknown')
        with patch.object(admission, 'PRODUCT_LESION_TYPE_CARDS', (self.card,)):
            self.assertEqual(statuses()[working.layer_id], 'predicted')
            for changes in ({'lesion_id': 'other'}, {'mask': np.roll(working.mask, 1, axis=2)},
                            {'provenance': {**working.provenance, 'modified': True}}):
                layers[working.layer_id] = replace(working, **changes)
                result = statuses()
                self.assertEqual(result[working.layer_id], 'unknown')
                self.assertEqual(result[self.layer.layer_id], 'predicted')
            layers[working.layer_id] = working
            self.assertEqual(statuses()[working.layer_id], 'predicted')
            for key, value in (('mask_sha256', '0' * 64),
                               ('source_binding', {**self.record['source_binding'], 'source_digest': 'f' * 64})):
                def corrupt(manifest, members, key=key, value=value):
                    meta = manifest['series'][0]
                    original = next(item for item in meta['layers'] if item['layer_id'] == self.layer.layer_id)
                    original['provenance'][key] = value
                    for row in meta['statistics']:
                        if row['layer_id'] == self.layer.layer_id:
                            row['provenance'] = original['provenance']
                    csv_bytes = store._summary_csv(manifest)
                    members['summary.csv'] = csv_bytes
                    manifest['summary']['sha256'] = hashlib.sha256(csv_bytes).hexdigest()

                statuses()
                _rewrite_project(path, corrupt)
                archived = path.read_bytes()
                offline = store.load_project_snapshot(path)
                self.assertEqual(path.read_bytes(), archived)
                self.assertTrue(all(r['type_status'] == 'unknown' for r in offline.series[sid].statistics))
                store.save_project_snapshot(store.capture_project_snapshot(offline), path)
                self.assertTrue(all(r['type_status'] == 'unknown'
                                    for r in store.load_project_snapshot(path).series[sid].statistics))

    def test_wrong_or_unknown_lesion_id_rejected_even_with_same_mask_and_version(self):
        for lesion_id in ('lesion-b', '', 'unknown', None):
            self.assertFalse(self.qualify(lesion_id=lesion_id).admitted)
        self.layer.lesion_id = None
        self.assertFalse(self.qualify().admitted)

    def test_multiple_lesions_admit_only_their_own_record(self):
        mask_b = np.roll(self.layer.mask, 2, axis=2)
        layer_b = replace(self.layer, layer_id='ai-lesion-b-v1', lesion_id='lesion-b', mask=mask_b)
        record_b = {**self.record, 'lesion_id': 'lesion-b', 'result_version': layer_b.layer_id,
                    'mask_sha256': hashlib.sha256(mask_b.tobytes()).hexdigest()}
        self.assertTrue(admission.qualify_lesion_type_prediction(
            self.card, record_b, series=self.series, layer=layer_b).admitted)
        for record, layer in ((self.record, layer_b), (record_b, self.layer)):
            self.assertFalse(admission.qualify_lesion_type_prediction(
                self.card, record, series=self.series, layer=layer).admitted)
        # 即使mask和版本恰好相同，另一病灶ID也不能套用该记录。
        self.assertFalse(admission.qualify_lesion_type_prediction(
            self.card, self.record, series=self.series,
            layer=replace(self.layer, lesion_id='lesion-b')).admitted)

    def test_placeholder_versions_rejected_even_when_layer_and_record_agree(self):
        for version in ('unknown', 'missing', 'none', 'false', 'not-established', '', ' UNKNOWN '):
            with self.subTest(version=version):
                decision = admission.qualify_lesion_type_prediction(
                    self.card, {**self.record, 'result_version': version}, series=self.series,
                    layer=replace(self.layer, layer_id=version))
                self.assertFalse(decision.admitted)
                self.assertIn('result_version', decision.failed_gates)
        for version in ('ai-lesion-a-v1', '1.2.3', 'ai-0123456789abcdef'):
            self.assertTrue(admission.qualify_lesion_type_prediction(
                self.card, {**self.record, 'result_version': version}, series=self.series,
                layer=replace(self.layer, layer_id=version)).admitted)

    def test_layer_version_and_mask_changes_rejected(self):
        for layer in (replace(self.layer, layer_id='ai-b-v1'), replace(self.layer, readonly=False),
                      replace(self.layer, kind='organ'), replace(self.layer, mask=None),
                      replace(self.layer, mask=np.zeros_like(self.layer.mask))):
            with self.subTest(layer=layer.layer_id, readonly=layer.readonly):
                self.assertFalse(admission.qualify_lesion_type_prediction(
                    self.card, self.record, series=self.series, layer=layer).admitted)

    def test_missing_layer_source_or_layer_binding_rejected(self):
        self.assertFalse(admission.qualify_lesion_type_prediction(self.card, self.record, series=self.series).admitted)
        self.assertFalse(admission.qualify_lesion_type_prediction(self.card, self.record, layer=self.layer).admitted)
        for provenance in ({}, {'source_binding': {**asdict(self.binding), 'series_instance_uid': generate_uid()}}):
            self.assertFalse(admission.qualify_lesion_type_prediction(
                self.card, self.record, series=self.series, layer=replace(self.layer, provenance=provenance)).admitted)

    def test_audit_positive_and_negative_controls(self):
        import p5_lesion_type_audit as audit

        with patch.object(audit, 'read_series_directory', return_value=SimpleNamespace(series=[self.series])):
            report = audit._verify_result_identity_and_binding_contracts(Path(self.temp.name))
        self.assertTrue(report['all_real_cards_rejected_for_lesion_type'])
        cases = {row['case']: row for row in report['negative_controls_verified']}
        self.assertIn('wrong_lesion_id', cases)
        self.assertTrue(all(row['rejected'] for row in cases.values()))


if __name__ == '__main__':
    unittest.main()
