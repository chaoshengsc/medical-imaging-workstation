#!/usr/bin/env python3
"""P5 逐病灶具体肿瘤类型识别（Lesion-Level Tumor Type Identification）只读核查与方案验证脚本。

本模块仅执行确定性只读文件校验与纯函数准入测试：
- 不发起任何网络下载；
- 不运行任何真实模型前向推理；
- 不进行任何模型训练；
- 不开放任何产品自动运行或病灶类型准入门（lesion_type_admission 保持 False）。

核心回答：
1. 现有本地模型/组件（KCL VS-Seg T1、Raidionics Meningioma v1.2 ONNX、NeuroVFM encoder+dx-mri、BiomedParse v2）
   各自具备什么能力、为什么当前全部不能直接作为逐病灶肿瘤类型识别器准入？
2. 现有本地数据集（VS-Seg 46 例留出集 + 2 例训练重叠隔离集、BraTS 2024 MEN-RT 500 例归档 + 9 例解包核查子集、
   ReMIND 临床胶质瘤 15 例与 ReMIND-017 临床脑膜瘤历史病例）具备什么空间与类别标签？
3. 为什么 NeuroVFM 的 ClassifyThenAggregate 虽有 74 类 patch-level MLP（`mlp(media_mlp) -> [N_tokens, 74]`），
   但在整套检查 token 上池化只能产生 `study_signal`（且在 VS-SEG-002/003 上同时高分激活 schwannoma 与 meningioma），
   不能直接当作具体病灶类别？
4. 历史 PKG-P4-04A 已执行；后续仍需另行定义和授权的验证包（PKG-P5-01A 掩膜受限 Token 探针核查包、
   PKG-P5-02 冻结编码器 + 3D 病灶 ROI 多类加拒识头一次性开发训练方案）的病例、资源上限、指标与停止条件是什么？
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from dataclasses import asdict, replace
from pathlib import Path

import numpy as np

from annotation_state import AnnotationLayer
from p5_remind_batch import p5_evidence_snapshot
from study_data import read_series_directory
from tumor_model_admission import (
    BIOMEDPARSE_CARD,
    KCL_VS_SEG_T1_CODE_COMMIT,
    KCL_VS_SEG_T1_MODEL_ID,
    KCL_VS_SEG_T1_WEIGHT_DIGEST,
    RESULT_IDENTITY_LESION_CANDIDATE_MASK,
    RESULT_IDENTITY_LESION_TYPE_PREDICTION,
    RESULT_IDENTITY_STUDY_SIGNAL,
    VS_SEG_CARD,
    EvidenceState,
    ModelAdmissionCard,
    TypeOutputScope,
    lesion_type_admission,
    qualify_lesion_type_prediction,
    qualify_vs_t1_source,
)

P5_READONLY_AUDIT_SCHEMA = 'mui-p5-lesion-type-readonly-audit-v2'
P5_CORRECTION_SCHEMA = 'mui-p5-model-evidence-corrections-v1'

NEUROVFM_REPO_COMMIT = '9240021d4ef5c262b21cee5d219c2adf65f4d42f'
NEUROVFM_ENCODER_SHA256 = '744cf058edf34be85118dd2b5410da6fa50dc0ebad648c73ead86eceb1398fc7'
NEUROVFM_DX_MRI_SHA256 = 'e3db6eee69db0d7ef291c1a9ed6de5a9ab4dd417d3fc10b184b43c012329492b'

RAIDIONICS_MENINGIOMA_ZIP_SHA256 = '62120ab8f8c9dc86bd14374b2aa33116d4fe828d16dd73d968c39b9023937ceb'
RAIDIONICS_MENINGIOMA_ONNX_SHA256 = 'b74764e90722b1071dab8b085be0d916f8f318d5bed987470fe15198febb81c8'

BRATS_MEN_RT_ZIP_MD5 = '5bd14a6794e5874b6dd2a09a64795a4c'
BRATS_MEN_RT_ZIP_BYTES = 11311988527
BRATS_MEN_RT_CLINICAL_XLSX_SHA256 = '3121bee84a9f4f0ec5dfb14d299aec8c00457336ea5c84e56b0cd1bfd04359f0'

NEUROVFM_STUDY_SIGNAL_CARD = ModelAdmissionCard(
    model_id='mlinslab-neurovfm-dx-mri',
    version=NEUROVFM_REPO_COMMIT,
    role='study-level-research-signal',
    task='study-level 74-label brain MRI multi-label classification',
    anatomy='brain',
    modality='MRI',
    required_sequences=('brain MRI study',),
    output_scope='study-level multi-label diagnostic score vector',
    type_scope=TypeOutputScope.NO_PREDICTION,
    weights=EvidenceState.VERIFIED,
    code=EvidenceState.VERIFIED,
    license=EvidenceState.NOT_ESTABLISHED,  # CC-BY-NC-SA-4.0 non-commercial restriction
    input_contract=EvidenceState.VERIFIED,
    patient_validation=EvidenceState.NOT_ESTABLISHED,
    negative_validation=EvidenceState.NOT_ESTABLISHED,
    ood_rejection=EvidenceState.NOT_ESTABLISHED,
    cpu_budget=EvidenceState.PENDING,
    task_compatibility=EvidenceState.NOT_ESTABLISHED,
    type_region_binding=EvidenceState.NOT_ESTABLISHED,
    automatic_execution=False,
    product_execution=False,
)

RAIDIONICS_MENINGIOMA_CARD = ModelAdmissionCard(
    model_id='raidionics-mri-meningioma-onnx-v12',
    version='1.2.0',
    role='conditional-research-candidate',
    task='meningioma binary segmentation in contrast-enhanced T1-weighted MRI',
    anatomy='brain/meninges',
    modality='MRI',
    required_sequences=('confirmed contrast-enhanced T1-weighted MRI',),
    output_scope='conditional candidate mask',
    type_scope=TypeOutputScope.NO_PREDICTION,
    weights=EvidenceState.VERIFIED,
    code=EvidenceState.VERIFIED,
    license=EvidenceState.VERIFIED,
    input_contract=EvidenceState.VERIFIED,
    patient_validation=EvidenceState.NOT_ESTABLISHED,
    negative_validation=EvidenceState.NOT_ESTABLISHED,
    ood_rejection=EvidenceState.NOT_ESTABLISHED,
    cpu_budget=EvidenceState.PENDING,
    task_compatibility=EvidenceState.PENDING,
    type_region_binding=EvidenceState.NOT_ESTABLISHED,
    automatic_execution=False,
    product_execution=False,
)


class P5AuditError(RuntimeError):
    """Raised when any P5 read-only evidence or contract check fails."""


def _sha256_file(path: Path) -> str:
    if not path.is_file() or path.is_symlink():
        raise P5AuditError(f'Expected regular file for SHA-256 check: {path}')
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _audit_local_components(annotation_root: Path, evidence: dict) -> list[dict]:
    # 1. KCL VS-Seg T1
    vs_weights = annotation_root / 'vs-seg-t1-20260923' / 'UNet2d5_Att_Hard_T1_final.zip'
    import zipfile
    with zipfile.ZipFile(vs_weights) as zf:
        checkpoint_bytes = zf.read('UNet2d5_Att_Hard_T1_final/model/best_metric_model.pth')
    if hashlib.sha256(checkpoint_bytes).hexdigest() != KCL_VS_SEG_T1_WEIGHT_DIGEST:
        raise P5AuditError('KCL VS-Seg T1 weights SHA-256 mismatch in P5 audit')

    # 2. Raidionics MRI Meningioma ONNX v1.2
    raid_dir = annotation_root / 'research_model_artifacts' / 'raidionics-meningioma-v12-95775129'
    raid_zip = raid_dir / 'Raidionics-MRI_Meningioma-ONNX-v12.zip'
    raid_asset = json.loads((raid_dir / 'asset_inspection.json').read_text(encoding='utf-8'))
    raid_onnx = json.loads((raid_dir / 'onnx_static_inspection.json').read_text(encoding='utf-8'))
    raid_lic = json.loads((raid_dir / 'license_source_inspection.json').read_text(encoding='utf-8'))
    raid_eval = json.loads(
        (raid_dir / 'brats-menrt-six-real-cpu-20261020-01' / 'gtv-evaluation-01' / 'evaluation.json').read_text(
            encoding='utf-8'
        )
    )
    raid_remind = json.loads(
        (raid_dir / 'remind017-real-cpu-20260927-01' / 'seg-reference-audit.json').read_text(encoding='utf-8')
    )
    if (raid_remind['reference_mask']['label'] != evidence['remind_017']['seg_display_label']
            or int(raid_remind['model_candidate']['foreground_voxels']) != 168
            or abs(float(raid_remind['overlap']['dice']) - 0.5808695652173913) > 1e-12):
        raise P5AuditError('Historical Raidionics ReMIND-017 result differs from pinned legacy evidence')
    if (not raid_zip.is_file()
            or raid_zip.stat().st_size != 68913186
            or raid_asset.get('archive_sha256') != RAIDIONICS_MENINGIOMA_ZIP_SHA256
            or raid_onnx.get('onnx_sha256') != RAIDIONICS_MENINGIOMA_ONNX_SHA256
            or raid_onnx['outputs'][0]['shape'] != ['unk__525', 160, 160, 160, 2]):
        raise P5AuditError('Raidionics MRI Meningioma v1.2 static asset contract mismatch')

    # 3. NeuroVFM (encoder + dx-mri)
    nv_dir = annotation_root / 'neurovfm-static-20260923'
    nv_contract = json.loads((nv_dir / 'checkpoint-contract.json').read_text(encoding='utf-8'))
    nv_state = json.loads((nv_dir / 'cpu-state-dict-load.json').read_text(encoding='utf-8'))
    nv_head_probe = json.loads((nv_dir / 'cpu-head-probe.json').read_text(encoding='utf-8'))
    nv_002 = json.loads((nv_dir / 'VS-SEG-002-technical-scores.json').read_text(encoding='utf-8'))
    nv_003 = json.loads((nv_dir / 'VS-SEG-003-technical-scores.json').read_text(encoding='utf-8'))
    if (nv_contract['source']['commit'] != NEUROVFM_REPO_COMMIT
            or nv_contract['encoder']['sha256'] != NEUROVFM_ENCODER_SHA256
            or nv_state['checkpoints']['diagnostic']['sha256'] != NEUROVFM_DX_MRI_SHA256
            or nv_head_probe['output_shape'] != [2, 74]
            or len(nv_contract['mri_labels']) != 74):
        raise P5AuditError('NeuroVFM static contract mismatch in P5 audit')

    tumor_labels_in_neurovfm = [
        lbl for lbl in nv_contract['mri_labels']
        if any(k in lbl for k in ('schwannoma', 'meningioma', 'glioma', 'metastasis', 'tumor', 'lymphoma', 'pituitary', 'craniopharyngioma', 'chordoma'))
    ]
    s002 = nv_002['study_level_uncalibrated_scores']
    s003 = nv_003['study_level_uncalibrated_scores']

    return [
        {
            'component_id': KCL_VS_SEG_T1_MODEL_ID,
            'version': KCL_VS_SEG_T1_CODE_COMMIT,
            'weights_sha256': KCL_VS_SEG_T1_WEIGHT_DIGEST,
            'license': 'Code Apache-2.0 / Weights CC-BY-4.0',
            'architecture_output': '2.5D UNet binary segmentation logits [1, 2, H, W, D] (Background vs Target)',
            'result_identity': RESULT_IDENTITY_LESION_CANDIDATE_MASK,
            'lesion_type_capability': 'none (single-target binary segmenter)',
            'why_cannot_classify_lesion_type': (
                'Outputs only a binary spatial mask; has no multi-class tumor classification head. '
                'Using the model target name ("vestibular schwannoma") as a lesion type prediction is '
                'permanently prohibited by qualify_lesion_type_prediction.'
            ),
            'lesion_type_admission': lesion_type_admission(VS_SEG_CARD).admitted,
        },
        {
            'component_id': 'raidionics-mri-meningioma-onnx-v12',
            'version': '1.2.0 (tag commit de369642416739b7f93fe95733d5ef83534efeca)',
            'archive_sha256': RAIDIONICS_MENINGIOMA_ZIP_SHA256,
            'onnx_sha256': RAIDIONICS_MENINGIOMA_ONNX_SHA256,
            'license': raid_lic['sources'][0]['license_title'],
            'architecture_output': '3D AGU-Net ONNX conv3d_36 [B, 160, 160, 160, 2] (Background, Tumor)',
            'result_identity': RESULT_IDENTITY_LESION_CANDIDATE_MASK,
            'exploratory_local_evidence': {
                'brats_men_rt_6_case_gtv_dice_mean': float(raid_eval['aggregate']['dice']['mean']),
                'brats_men_rt_6_case_gtv_dice_median': float(raid_eval['aggregate']['dice']['median']),
                'brats_men_rt_6_case_zero_dice_cases': sum(
                    1 for c in raid_eval['cases'] if float(c['metrics']['dice']) == 0.0
                ),
                'remind_017_meningioma_case': {
                    'clinical_histopathology': evidence['remind_017']['clinical_histopathology'],
                    'clinical_who_grade': evidence['remind_017']['clinical_who_grade'],
                    'seg_display_label': raid_remind['reference_mask']['label'],
                    'predicted_foreground_voxels': int(raid_remind['model_candidate']['foreground_voxels']),
                    'overlap_dice_with_seg': float(raid_remind['overlap']['dice']),
                    'finding': (
                        'Historical Raidionics candidate overlaps the ReMIND-017 SEG (168 voxels, '
                        'Dice 0.5809). Pinned clinical histopathology is Atypical meningioma, WHO 2; '
                        'the SEG display word Glioma is a template conflict and cannot prove glioma OOD.'
                    ),
                },
            },
            'why_cannot_classify_lesion_type': (
                'Outputs 2-channel binary segmentation (Background, Tumor) with no tumor-type head, '
                'and its ReMIND-017 overlap is a meningioma case, not a glioma OOD test.'
            ),
            'lesion_type_admission': lesion_type_admission(RAIDIONICS_MENINGIOMA_CARD).admitted,
        },
        {
            'component_id': 'mlinslab-neurovfm-encoder-and-dx-mri',
            'version': NEUROVFM_REPO_COMMIT,
            'encoder_sha256': NEUROVFM_ENCODER_SHA256,
            'diagnostic_head_sha256': NEUROVFM_DX_MRI_SHA256,
            'license': 'Code MIT / Weights CC-BY-NC-SA-4.0 (non-commercial restriction)',
            'architecture_output': (
                'ViT-Base 3D patch encoder (136 tensors, 85,803,234 params, 4x16x16 patches at 4x1x1 mm -> [N_tokens, 768]) '
                '+ ClassifyThenAggregate MIL head (16 tensors, 946,088 params, MLP 768->384->74 + gated attention -> [B, 74])'
            ),
            'result_identity_unmodified': RESULT_IDENTITY_STUDY_SIGNAL,
            'tumor_related_labels_in_74_vocab': tumor_labels_in_neurovfm,
            'empirical_study_level_coactivation_on_vs_cases': {
                'VS-SEG-002': {
                    'foreground_tokens': int(nv_002['foreground_tokens']),
                    'cpu_forward_seconds': float(nv_002['cpu_forward_seconds']),
                    'peak_rss_bytes': int(nv_002['peak_rss_bytes']),
                    'schwannoma': float(s002['schwannoma']),
                    'nerve_tumor': float(s002['nerve_tumor']),
                    'meningioma': float(s002['meningioma']),
                    'lymphoma': float(s002['lymphoma']),
                    'brain_metastasis': float(s002['brain_metastasis']),
                    'glioma': float(s002['glioma']),
                },
                'VS-SEG-003': {
                    'foreground_tokens': int(nv_003['foreground_tokens']),
                    'cpu_forward_seconds': float(nv_003['cpu_forward_seconds']),
                    'peak_rss_bytes': int(nv_003['peak_rss_bytes']),
                    'schwannoma': float(s003['schwannoma']),
                    'nerve_tumor': float(s003['nerve_tumor']),
                    'meningioma': float(s003['meningioma']),
                    'lymphoma': float(s003['lymphoma']),
                    'brain_metastasis': float(s003['brain_metastasis']),
                    'glioma': float(s003['glioma']),
                },
            },
            'technical_mechanism_analysis': {
                'has_patch_level_mlp_logits': True,
                'patch_mlp_layers': 'MLP(768 -> 384 -> 74) applied per 3D patch token before attention pooling',
                'why_unmodified_study_pooling_is_rejected': (
                    '1) Standard DiagnosticHead.predict() pools all 283-335 foreground tokens across the whole '
                    'study without restricting to a specific lesion mask (study_signal, not bound to lesion_id/mask_sha256). '
                    '2) The 74 independent sigmoid outputs are uncalibrated multi-label study scores: on VS-SEG-002 '
                    'and VS-SEG-003, both schwannoma (0.9961 / 0.9984) and meningioma (0.8396 / 0.9769) fire > 0.83 '
                    'simultaneously, so study-level top/threshold scores cannot resolve mutually exclusive lesion type. '
                    '3) Weights carry CC-BY-NC-SA-4.0 license, which blocks commercial distribution unless replaced or '
                    'used only as an offline research benchmark.'
                ),
                'can_patch_tokens_be_restricted_to_lesion_mask_in_research': (
                    'Yes, as a bounded P5 research probe (PKG-P5-01A): because ClassifyThenAggregate computes '
                    'patch_logits = self.mlp(media_mlp) of shape [N_tokens, 74] on token coordinates (d, h, w), '
                    'a candidate lesion mask resampled to the 4x1x1 mm token grid can select only tokens intersecting '
                    'the lesion ROI. However, because ViT self-attention and ClassifyThenAggregate output_scale/bias '
                    'were trained on full-brain multi-sequence bags, mask-restricted token pooling is an unverified '
                    'adaptation that must be falsified/calibrated on held-out VS vs Meningioma vs Glioma lesions before '
                    'any claim is made.'
                ),
            },
            'lesion_type_admission': lesion_type_admission(NEUROVFM_STUDY_SIGNAL_CARD).admitted,
        },
        {
            'component_id': BIOMEDPARSE_CARD.model_id,
            'version': BIOMEDPARSE_CARD.version,
            'weights_on_disk_in_mui': False,
            'result_identity': RESULT_IDENTITY_LESION_CANDIDATE_MASK,
            'why_cannot_classify_lesion_type': (
                'Text-prompted conditional segmenter; echoing the user/caller prompt text as a tumor type '
                'is prohibited, and the 4.46 GB historical weights were not carried over into MUI.'
            ),
            'lesion_type_admission': lesion_type_admission(BIOMEDPARSE_CARD).admitted,
        },
    ]


def _audit_local_datasets(annotation_root: Path, evidence: dict) -> dict:
    # 1. VS-Seg held-out 46 cases + 2 quarantined training-overlap cases
    vs_test_dir = annotation_root / 'vs-seg-test-20260923'
    vs_manifest = json.loads((vs_test_dir / 'manifest.json').read_text(encoding='utf-8'))
    vs_rec_dir = annotation_root / 'recovered_vestibular_schwannoma_cases'
    vs_rec_manifest = json.loads((vs_rec_dir / 'manifest.json').read_text(encoding='utf-8'))

    # 2. BraTS 2024 MEN-RT archive + clinical metadata + 9 inspected cases (3 in header-preflight + 6 in six-real-cpu)
    men_dir = annotation_root / 'research_model_artifacts' / 'brats-men-rt-20260928'
    men_acq = json.loads((men_dir / 'acquisition.json').read_text(encoding='utf-8'))
    men_inv = json.loads((men_dir / 'archive_inventory.json').read_text(encoding='utf-8'))
    men_clin = json.loads(
        (men_dir / 'clinical-metadata-syn65415290-v2' / 'schema-and-three-case-check.json').read_text(
            encoding='utf-8'
        )
    )
    men_pre3 = json.loads((men_dir / 'header-preflight-20260930-01' / 'report.json').read_text(encoding='utf-8'))
    raid_dir = annotation_root / 'research_model_artifacts' / 'raidionics-meningioma-v12-95775129'
    men_pre6 = json.loads(
        (raid_dir / 'brats-menrt-six-real-cpu-20261020-01' / 'preflight' / 'report.json').read_text(encoding='utf-8')
    )

    # 3. ReMIND-017 single case

    if (men_acq.get('actual_md5') != BRATS_MEN_RT_ZIP_MD5
            or men_acq.get('actual_bytes') != BRATS_MEN_RT_ZIP_BYTES
            or men_inv.get('unique_file_parent_directories') != 500
            or men_clin.get('file_sha256') != BRATS_MEN_RT_CLINICAL_XLSX_SHA256):
        raise P5AuditError('BraTS 2024 MEN-RT local dataset inventory check failed')

    pre3_cases = [p['archive_parent'].split('/')[-1] for p in men_pre3['pairs']]
    pre6_cases = [p['archive_parent'].split('/')[-1] for p in men_pre6['pairs']]

    return {
        'vestibular_schwannoma_cet1': {
            'source': 'TCIA Vestibular-Schwannoma-SEG',
            'format': '3D ceT1 DICOM + axis-corrected RTSTRUCT NIfTI reference masks',
            'quarantined_training_overlap_cases': [c['patient_id'] for c in vs_rec_manifest['cases']],
            'held_out_test_cases_count': len(
                {d['case_number'] for d in vs_manifest.get('downloads', []) if isinstance(d, dict) and 'case_number' in d}
            ),
            'tumor_type_label': 'vestibular_schwannoma',
            'role_in_p4_p5': (
                '2 quarantined training-overlap cases (VS-SEG-002/003) available for dev/calibration only; '
                '46 held-out cases (VS-SEG-202 pilot + 45 batch VS-SEG-203..250) reserved for held-out evaluation.'
            ),
        },
        'meningioma_cet1': {
            'source': 'Synapse syn60085033 BraTS2024-MEN-RT-TrainingData.zip + syn65415290 clinical metadata v2',
            'format': '3D T1c NIfTI (*_t1c.nii.gz) + radiotherapy GTV NIfTI (*_gtv.nii.gz)',
            'archive_total_cases': int(men_inv['unique_file_parent_directories']),
            'clinical_metadata_rows': int(men_clin['row_count']),
            'already_inspected_3_cases': pre3_cases,
            'already_evaluated_6_cases': pre6_cases,
            'tumor_type_label': 'meningioma',
            'known_limitations': [
                'Stored as NIfTI (not DICOM), so cannot pass DICOM SOP/UID SourceBinding without a dedicated NIfTI research adapter.',
                'Reference mask is radiotherapy GTV (may include dural tail or postoperative cavity), and clinical metadata lacks pre/postoperative status.',
            ],
        },
        'glioma_cet1': {
            'source': 'TCIA ReMIND glioma batch15 pinned clinical manifest',
            'format': 'DICOM MRI/SEG research batch; masks require source binding and manual review',
            'cases_count': evidence['glioma_manifest_cases'],
            'data_stage': evidence['cohort_stage'],
            'reference_mask_assisted': evidence['reference_mask_assisted'],
            'source_label_confounding': evidence['source_label_confounding'],
            'known_limitations': [
                '15 clinical glioma cases are prepared; no classifier has been trained or validated for tumor-type generalization.',
                '45-case cohort is reference-mask-assisted and source-label-confounded (source-only validation 15/15).',
                'ReMIND-017 historical SEG display label conflicts with clinical meningioma histopathology.',
            ],
        },
        'remind_017_clinical_meningioma': evidence['remind_017'],
        'negative_tumor_free_cet1': {
            'cases_count': 0,
            'status': 'missing_on_local_disk',
            'explanation': 'Zero confirmed tumor-free contrast-enhanced T1 brain/IAC MRI series exist in Annotation_Projects.',
        },
        'other_brain_tumor_types_cet1': {
            'brain_metastasis_cases_count': 0,
            'pituitary_adenoma_cases_count': 0,
            'status': 'missing_on_local_disk',
        },
    }


def _verify_result_identity_and_binding_contracts(annotation_root: Path) -> dict:
    """Verify programmatically that qualify_lesion_type_prediction enforces all P5 contracts."""
    dicom_203 = annotation_root / 'vs-seg-test-20260923' / 'rtutils-dicom' / 'case_203' / 't1'
    series_203 = read_series_directory(str(dicom_203)).series[0]
    src_dec = qualify_vs_t1_source(series_203)
    if not src_dec.qualified or src_dec.source_binding is None:
        raise P5AuditError('Failed to qualify VS-SEG-203 source series in P5 contract check')
    binding = src_dec.source_binding

    dummy_mask = np.zeros(series_203.volume.shape, dtype=np.uint8)
    center = tuple(size // 2 for size in dummy_mask.shape)
    dummy_mask[tuple(slice(max(0, c - 2), min(size, c + 3))
                     for c, size in zip(center, dummy_mask.shape, strict=True))] = 1
    dummy_mask_sha = hashlib.sha256(np.ascontiguousarray(dummy_mask).tobytes()).hexdigest()
    readonly_layer = AnnotationLayer(
        layer_id='ai-candidate-v1',
        kind='lesion',
        mask=dummy_mask,
        readonly=True,
        provenance={'model_id': KCL_VS_SEG_T1_MODEL_ID, 'type_status': 'unknown',
                    'source_binding': asdict(binding)},
        lesion_id='lesion-001',
    )

    base_valid_record = {
        'result_identity': RESULT_IDENTITY_LESION_TYPE_PREDICTION,
        'source_kind': 'lesion_roi_classifier',
        'lesion_id': 'lesion-001',
        'result_version': 'ai-candidate-v1',
        'mask_sha256': dummy_mask_sha,
        'source_binding': asdict(binding),
        'type_prediction': 'vestibular_schwannoma',
    }

    # 1) Real cards (VS_SEG_CARD, NEUROVFM_STUDY_SIGNAL_CARD, RAIDIONICS_MENINGIOMA_CARD, BIOMEDPARSE_CARD)
    # must ALL be rejected by qualify_lesion_type_prediction even when record fields are complete.
    for card_name, card_obj in (
        ('VS_SEG_CARD', VS_SEG_CARD),
        ('NEUROVFM_STUDY_SIGNAL_CARD', NEUROVFM_STUDY_SIGNAL_CARD),
        ('RAIDIONICS_MENINGIOMA_CARD', RAIDIONICS_MENINGIOMA_CARD),
        ('BIOMEDPARSE_CARD', BIOMEDPARSE_CARD),
    ):
        dec = qualify_lesion_type_prediction(
            card_obj, base_valid_record, series=series_203, layer=readonly_layer
        )
        if dec.admitted or 'type_region_binding' not in dec.failed_gates:
            raise P5AuditError(f'{card_name} must fail qualify_lesion_type_prediction on type_region_binding')

    # 2) Construct a synthetic admitted card to test record-level negative controls
    synthetic_admitted_type_card = ModelAdmissionCard(
        model_id='synthetic-admitted-lesion-classifier',
        version='1.0.0',
        role='lesion-type-classifier',
        task='per-lesion brain tumor classification from ceT1 MRI and bound lesion mask',
        anatomy='brain',
        modality='MRI',
        required_sequences=('confirmed contrast-enhanced T1-weighted MRI',),
        output_scope='per-lesion tumor type prediction',
        type_scope=TypeOutputScope.PER_LESION_TUMOR_TYPE,
        weights=EvidenceState.VERIFIED,
        code=EvidenceState.VERIFIED,
        license=EvidenceState.VERIFIED,
        input_contract=EvidenceState.VERIFIED,
        patient_validation=EvidenceState.VERIFIED,
        negative_validation=EvidenceState.VERIFIED,
        ood_rejection=EvidenceState.VERIFIED,
        cpu_budget=EvidenceState.VERIFIED,
        task_compatibility=EvidenceState.VERIFIED,
        type_region_binding=EvidenceState.VERIFIED,
        automatic_execution=True,
        product_execution=True,
    )

    pos_dec = qualify_lesion_type_prediction(
        synthetic_admitted_type_card, base_valid_record, series=series_203, layer=readonly_layer
    )
    if not pos_dec.admitted:
        raise P5AuditError(f'Synthetic complete lesion-type record failed: {pos_dec.failed_gates}')

    negative_cases = [
        (
            'study_signal_smuggled_as_type',
            {**base_valid_record, 'result_identity': RESULT_IDENTITY_STUDY_SIGNAL},
            'result_identity',
        ),
        (
            'study_level_max_score_source',
            {**base_valid_record, 'source_kind': 'study_level_max_score'},
            'prohibited_type_source',
        ),
        (
            'segmentation_target_name_source',
            {**base_valid_record, 'segmentation_target_name': 'vestibular schwannoma'},
            'prohibited_type_source',
        ),
        (
            'prompt_name_source',
            {**base_valid_record, 'prompt_name': 'vestibular schwannoma'},
            'prohibited_type_source',
        ),
        (
            'missing_lesion_id',
            {**base_valid_record, 'lesion_id': ''},
            'lesion_id',
        ),
        (
            'wrong_lesion_id',
            {**base_valid_record, 'lesion_id': 'lesion-002'},
            'lesion_id',
        ),
        (
            'wrong_result_version',
            {**base_valid_record, 'result_version': 'working-manual'},
            'result_version',
        ),
        (
            'tampered_mask_sha256',
            {**base_valid_record, 'mask_sha256': '0' * 64},
            'mask_sha256',
        ),
        (
            'tampered_source_binding',
            {
                **base_valid_record,
                'source_binding': {**asdict(binding), 'source_digest': 'f' * 64},
            },
            'source_binding',
        ),
    ]
    verified_negatives = []
    for label, bad_rec, expected_gate in negative_cases:
        d = qualify_lesion_type_prediction(
            synthetic_admitted_type_card, bad_rec, series=series_203, layer=readonly_layer
        )
        if d.admitted or expected_gate not in d.failed_gates:
            raise P5AuditError(
                f'Negative control {label} expected gate {expected_gate}, got {d.failed_gates}'
            )
        verified_negatives.append({'case': label, 'rejected': True, 'failed_gates': list(d.failed_gates)})

    for placeholder in ('', 'unknown', 'missing', 'none', 'false', 'not-established'):
        # 记录和图层同时改成同一占位版本，不能靠版本相等误获准入。
        decision = qualify_lesion_type_prediction(
            synthetic_admitted_type_card, {**base_valid_record, 'result_version': placeholder},
            series=series_203, layer=replace(readonly_layer, layer_id=placeholder))
        if decision.admitted or 'result_version' not in decision.failed_gates:
            raise P5AuditError(f'Placeholder result version admitted: {placeholder!r}')
        verified_negatives.append({'case': 'placeholder_result_version_' + (placeholder or 'empty'),
                                   'rejected': True, 'failed_gates': list(decision.failed_gates)})

    return {
        'all_real_cards_rejected_for_lesion_type': True,
        'prohibited_sources_enforced': [
            'study_signal',
            'study_level_max_score',
            'prompt_name',
            'segmentation_target_name',
            'target_name',
        ],
        'required_bindings_enforced': [
            'lesion_id (exact match to the read-only AI lesion layer)',
            'result_version (read-only AI lesion layer)',
            'mask_sha256 (exact C-order uint8 mask digest)',
            'layer_source_binding (same verified source as the prediction)',
            'source_binding (StudyUID + SeriesUID + source_digest + geometry_digest + ordered_sop_digest)',
        ],
        'negative_controls_verified': verified_negatives,
    }


def _build_p5_verification_packages(evidence: dict) -> list[dict]:
    return [
        {
            'package_id': 'PKG-P4-04A',
            'title': 'PKG-P4-04A 历史已完成的非 VS 脑膜瘤核查',
            'purpose': (
                '历史单次授权已用完；7 例均为非 VS 脑膜瘤，不能据此声称胶质瘤 OOD 验证。'
            ),
            'status': evidence['p4_execution']['status'],
            'authorization_consumed': True,
            'requires_user_authorization': False,
            'authorized_in_current_turn': False,
            'cases': [
                'ReMIND-017 (clinical atypical meningioma WHO 2; historical SEG display Glioma)',
                'BraTS-MEN-RT-0498-1 (sample-01)',
                'BraTS-MEN-RT-0299-1 (sample-02)',
                'BraTS-MEN-RT-0478-1 (sample-03)',
                'BraTS-MEN-RT-0422-1 (sample-04)',
                'BraTS-MEN-RT-0528-1 (sample-05)',
                'BraTS-MEN-RT-0200-1 (sample-06)',
            ],
            'model_id': KCL_VS_SEG_T1_MODEL_ID,
            'model_version': KCL_VS_SEG_T1_CODE_COMMIT,
            'weights_sha256': KCL_VS_SEG_T1_WEIGHT_DIGEST,
            'resource_limits': {
                'device': 'cpu',
                'threads': 1,
                'sampled_process_group_rss_stop_bytes': 16 * 1024**3,
                'rss_poll_interval_seconds': 0.5,
                'timeout_seconds_per_case': 900,
                'max_attempts_per_case': 1,
            },
            'metrics': [
                'ood_non_empty_prediction_rate (fraction of non-VS tumor cases with >0 predicted voxels)',
                'predicted_voxels_and_volume_ml_per_case',
                'overlap_with_non_vs_tumor_gtv_or_seg (whether VS-Seg falsely segments non-VS enhancing tumors)',
                'type_unknown_preservation_rate (must be 100%)',
            ],
            'stopping_conditions': [
                'Single pass (max_attempts=1 per case), no threshold or post-processing changes.',
                'Does not auto-close ood_rejection if N<20 or if false activation exceeds acceptance criteria.',
            ],
        },
        {
            'package_id': 'PKG-P5-01A',
            'title': 'NeuroVFM 病灶掩膜受限 Token 探针（Mask-Restricted Patch-Token Probe）可行性与证伪包',
            'purpose': (
                '检验本地已缓存的 NeuroVFM 编码器（744cf058...）与诊断头（e3db6eee...）在将输入/池化严格限制在'
                '候选病灶掩膜对应的 3D patch tokens（而非整套检查 300+ 个背景外 token）时，能否消除整套检查池化'
                '中 schwannoma 与 meningioma 同高分共激活的现象，并评估其在开发隔离集（2 例 VS 训练重叠病例 + '
                '3 例已解包 BraTS-MEN-RT 脑膜瘤病例 + 1 例 ReMIND-017 临床脑膜瘤）上的逐病灶区分度。'
            ),
            'requires_user_authorization': True,
            'authorized_in_current_turn': False,
            'cases': [
                'VS-SEG-002 (quarantined VS dev case, 12,812/ref voxels)',
                'VS-SEG-003 (quarantined VS dev case)',
                'BraTS-MEN-RT-0298-1 (header-preflight sample-01, meningioma + GTV)',
                'BraTS-MEN-RT-0260-1 (header-preflight sample-02, meningioma + GTV)',
                'BraTS-MEN-RT-0406-1 (header-preflight sample-03, meningioma + GTV)',
                'ReMIND-017 (clinical atypical meningioma WHO 2; SEG display label conflicts)',
            ],
            'model_id': 'mlinslab-neurovfm-encoder-and-dx-mri',
            'model_version': NEUROVFM_REPO_COMMIT,
            'weights_sha256': {
                'encoder': NEUROVFM_ENCODER_SHA256,
                'dx_mri_head': NEUROVFM_DX_MRI_SHA256,
            },
            'resource_limits': {
                'device': 'cpu',
                'threads': 1,
                'sampled_process_group_rss_stop_bytes': 8 * 1024**3,
                'rss_poll_interval_seconds': 0.5,
                'timeout_seconds_per_case': 300,
                'max_attempts_per_case': 1,
            },
            'metrics': [
                'lesion_token_count_per_mask',
                'per_lesion_top1_and_margin (schwannoma vs meningioma vs glioma logit/prob margin)',
                'coactivation_rate_above_0_5 (whether restricting to lesion tokens reduces false coactivation)',
                'sensitivity_to_1voxel_mask_refinement (verifying binding to exact mask_sha256)',
            ],
            'stopping_conditions': [
                'Strictly dev/calibration cases only; zero held-out VS-SEG-202..250 cases may be touched.',
                'If mask-restricted zero-shot NeuroVFM tokens still co-activate multiple tumor types or fail to separate VS from Meningioma on dev cases, immediately falsify zero-shot NeuroVFM head reuse and proceed to PKG-P5-02.',
                'Even if separable on dev cases, CC-BY-NC-SA-4.0 license and uncalibrated logits keep lesion_type_admission=False.',
            ],
        },
        {
            'package_id': 'PKG-P5-02',
            'title': '开发阶段一次性固定训练的 3D 病灶 ROI 多类 + 未知拒识分类头方案（待 PKG-P5-01A 结论与用户授权）',
            'purpose': (
                '当现成零样本/研究头无法满足逐病灶绑定或校准要求时，按主线第三步要求：在开发阶段基于患者级划分'
                '训练并冻结一个轻量级 3D 病灶 ROI 分类器（输入：源空间配准的 ceT1 病灶裁剪块 + 精确二值掩膜通道；'
                '输出：受控类别概率 + OOD/未知能量拒识分），最终向用户部署冻结权重（用户无需训练）。'
            ),
            'requires_user_authorization': True,
            'authorized_in_current_turn': False,
            'prerequisite_data_and_license_gates': [
                'License gate: If commercial-free distribution is required, backbone must use Apache-2.0 / BSD / MIT weights (e.g., frozen KCL/Raidionics encoder features or scratch 3D ResNet-18 ROI classifier) rather than CC-BY-NC-SA-4.0 NeuroVFM weights.',
                'Data gate: 15 ReMIND clinical glioma cases and a 45-case cohort are prepared but untrained, reference-mask-assisted and source-label-confounded; source-only validation is 15/15. Independent tumor-type generalization is unproven.',
            ],
            'binding_contract': {
                'result_identity': RESULT_IDENTITY_LESION_TYPE_PREDICTION,
                'required_inputs': ['series_volume_with_source_binding', 'bound_lesion_mask_zyx', 'lesion_id', 'result_version'],
                'invalidated_on_mask_edit': True,
                'fallback_display_when_unadmitted_or_abstained': '类型待确认（原多瘤种识别目标仍未完成）',
            },
        },
    ]


def audit_p5_lesion_type_readonly(project_root: str | Path | None = None) -> dict:
    """Run the deterministic P5 read-only lesion-type capability, data, and contract audit."""
    root = (
        Path(project_root).expanduser().resolve()
        if project_root is not None
        else Path(__file__).resolve().parent
    )
    annotation_root = root / 'Annotation_Projects'
    if not annotation_root.is_dir():
        raise P5AuditError(f'Annotation_Projects directory not found under {root}')

    evidence = p5_evidence_snapshot(root)
    components = _audit_local_components(annotation_root, evidence)
    datasets = _audit_local_datasets(annotation_root, evidence)
    contract_verification = _verify_result_identity_and_binding_contracts(annotation_root)
    packages = _build_p5_verification_packages(evidence)

    return {
        'schema': P5_READONLY_AUDIT_SCHEMA,
        'status': 'PASS_READONLY_AUDIT_LESION_TYPE_ADMISSION_GATED',
        'scope_boundaries_enforced': {
            'new_downloads_executed': False,
            'model_training_executed': False,
            'real_model_inference_executed_this_invocation': False,
            'historical_pkg_p4_04a_real_forward_executed': True,
            'lesion_type_admission_opened': False,
            'ui_fallback_for_all_current_candidates': '类型未知 / 类型待确认（原类型识别目标仍未完成）',
        },
        'local_candidate_components': components,
        'local_datasets_and_class_coverage': datasets,
        'result_identity_and_binding_verification': contract_verification,
        'next_verification_packages': packages,
        'current_metadata_evidence': evidence,
    }


def build_p5_correction_report(project_root: str | Path | None = None) -> dict:
    """Build a lightweight correction; no image, model, training or full audit reads."""
    root = Path(project_root).resolve() if project_root else Path(__file__).resolve().parent
    evidence = p5_evidence_snapshot(root)
    return {
        'schema': P5_CORRECTION_SCHEMA,
        'status': 'CORRECTIONS_ONLY_NOT_FULL_REAUDIT',
        'evidence': evidence,
        'corrected_claims': {
            'remind_017': 'Clinical Atypical meningioma WHO 2; SEG display Glioma is conflicting template text. Raidionics 168 voxels / Dice 0.5808695652173913 does not demonstrate glioma OOD.',
            'local_glioma': 'Pinned manifests record 15 clinically selected glioma cases and a 45-record cohort. Cohort stage is prepared but untrained, reference-mask-assisted, source-label-confounded; source-only validation is 15/15. This metadata read does not revalidate pixel assets.',
            'pkg_p4_04a': 'Per pinned historical execution receipt, seven CPU forwards completed on seven non-VS meningioma cases. Single-run authorization consumed. No current executable command is supplied.',
        },
        'legacy_raw_evidence': {
            name: evidence['sources'][name] for name in ('legacy_p5', 'legacy_ood', 'p4_execution')
        },
        'product_execution_admission_opened_by_this_correction': False,
        'lesion_type_admission_opened_by_this_correction': False,
        'not_revalidated_this_invocation': [
            'DICOM and SEG source bytes or geometry',
            'ROI pixel assets and source binding',
            'current physical model weight bytes',
            'model inference, training, clinical performance, and patient-level generalization',
        ],
        'limitations': [
            'The pinned SEG reference receipt is historical metadata, not a new DICOM SEG decode; referenced-series and per-frame SOP links were not revalidated.',
            'Raidionics 168 voxels and Dice 0.5808695652173913 describe fixed-mask overlap only, not specificity or patient validation.',
            'Pinned manifest and cohort counts are metadata records, not a new physical availability check of every source image or mask.',
        ],
        'next_step': 'Define a new, separately reviewed small glioma OOD package; verify source labels, mask provenance, and authorization before any forward.',
    }


def write_new_audit_report(report: dict, path: Path) -> None:
    """Create one report exclusively so a sealed historical or prior report is never replaced."""
    if path.is_symlink() or path.exists() or any(p.is_symlink() for p in path.parents):
        raise P5AuditError(f'Correction output already exists or is linked: {path}')
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + '\n').encode()
    with tempfile.NamedTemporaryFile(mode='wb', dir=path.parent, prefix='.p5-audit-', delete=False) as out:
        tmp_path = Path(out.name)
        try:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
            try:
                os.link(tmp_path, path)  # atomic publish, fails if the final name already exists
            except FileExistsError as exc:
                raise P5AuditError(f'Correction output already exists: {path}') from exc
        finally:
            tmp_path.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Run P5 read-only lesion-type audit.')
    parser.add_argument('--output', type=Path, default=None, help='Optional JSON output path.')
    parser.add_argument('--corrections-only', action='store_true', help='Read only pinned small evidence; emit a new correction report.')
    args = parser.parse_args(argv)

    report = build_p5_correction_report() if args.corrections_only else audit_p5_lesion_type_readonly()
    serialized = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False)
    if args.output is not None:
        out_path = args.output.expanduser().absolute()
        write_new_audit_report(report, out_path)
    print(serialized)
    return 0


__all__ = [
    'NEUROVFM_DX_MRI_SHA256',
    'NEUROVFM_ENCODER_SHA256',
    'NEUROVFM_REPO_COMMIT',
    'NEUROVFM_STUDY_SIGNAL_CARD',
    'P5AuditError',
    'P5_READONLY_AUDIT_SCHEMA',
    'RAIDIONICS_MENINGIOMA_CARD',
    'RAIDIONICS_MENINGIOMA_ONNX_SHA256',
    'RAIDIONICS_MENINGIOMA_ZIP_SHA256',
    'audit_p5_lesion_type_readonly',
    'build_p5_correction_report',
    'main',
]


if __name__ == '__main__':
    raise SystemExit(main())
