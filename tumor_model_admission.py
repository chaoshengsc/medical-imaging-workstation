"""肿瘤模型证据卡与产品执行准入；纯函数、缺证据即拒绝。"""
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path

import numpy as np


class EvidenceState(str, Enum):
    """A verified state is the only state that can satisfy an admission gate."""

    VERIFIED = 'verified'
    PENDING = 'pending'
    NOT_ESTABLISHED = 'not-established'
    HISTORICAL = 'historical'
    UNKNOWN = 'unknown'


class TypeOutputScope(str, Enum):
    """Closed vocabulary for whether a task emits a per-lesion tumor type."""

    NO_PREDICTION = 'no-prediction'
    PER_LESION_TUMOR_TYPE = 'per-lesion-tumor-type'


class ResultIdentityKind(str, Enum):
    """Three strictly separated output identities in the workstation."""

    STUDY_SIGNAL = 'study_signal'
    LESION_CANDIDATE_MASK = 'lesion_candidate_mask'
    LESION_TYPE_PREDICTION = 'lesion_type_prediction'


RESULT_IDENTITY_STUDY_SIGNAL = ResultIdentityKind.STUDY_SIGNAL.value
RESULT_IDENTITY_LESION_CANDIDATE_MASK = ResultIdentityKind.LESION_CANDIDATE_MASK.value
RESULT_IDENTITY_LESION_TYPE_PREDICTION = ResultIdentityKind.LESION_TYPE_PREDICTION.value


class CandidateAdmissionError(ValueError):
    """Candidate mask ingestion or result-identity separation failed closed."""

    def __init__(self, failed_gates):
        self.failed_gates = tuple(dict.fromkeys(failed_gates))
        super().__init__('Candidate mask rejected: ' + ', '.join(self.failed_gates))



class SequenceEvidenceState(str, Enum):
    """Three-state evidence vocabulary used by research-model admission."""

    CONFIRMED = 'confirmed'
    UNKNOWN = 'unknown'
    CONFLICT = 'conflict'


@dataclass(frozen=True)
class MRISequenceEvidence:
    """A recorded sequence conclusion, separate from a model prediction."""

    state: SequenceEvidenceState
    sequence: str
    basis: str
    record_digest: str
    source_binding: object = None


@dataclass(frozen=True)
class SequenceQualificationDecision:
    qualified: bool
    failed_gates: tuple[str, ...]


_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_CONFIRMED_T1 = 'contrast-enhanced-t1-weighted'
_ACCEPTED_SEQUENCE_BASES = frozenset({'human-reviewed-record', 'source-manifest'})


def qualify_contrast_enhanced_t1(evidence, source_binding):
    """Admit ceT1 only from a durable human or source-manifest record."""
    failed = []
    if not isinstance(evidence, MRISequenceEvidence):
        return SequenceQualificationDecision(False, ('sequence_evidence',))
    if evidence.state is not SequenceEvidenceState.CONFIRMED:
        failed.append('state')
    if evidence.sequence != _CONFIRMED_T1:
        failed.append('sequence')
    if evidence.basis not in _ACCEPTED_SEQUENCE_BASES:
        failed.append('basis')
    if not isinstance(evidence.record_digest, str) or not _SHA256_RE.fullmatch(
            evidence.record_digest):
        failed.append('record_digest')
    if evidence.source_binding != source_binding:
        failed.append('source_binding')
    return SequenceQualificationDecision(not failed, tuple(failed))


def dicom_fields_sequence_evidence(source_binding=None, series_description='',
                                   contrast_bolus_agent=''):
    """Record DICOM text as unknown; these fields never auto-confirm T1c."""
    material = f'{series_description}\0{contrast_bolus_agent}'.encode()
    return MRISequenceEvidence(
        state=SequenceEvidenceState.UNKNOWN,
        sequence='unknown', basis='dicom-fields-only',
        record_digest=hashlib.sha256(material).hexdigest(),
        source_binding=source_binding)


@dataclass(frozen=True)
class ModelSourceIdentity:
    """Auditable upstream identity; availability does not authorize execution."""

    upstream_repository: str
    code_commit: str
    code_license: str
    weights_doi: str
    weights_file: str
    weights_file_size: int
    weights_file_md5: str
    weights_sha256: str
    weights_license: str
    upstream_requirements_digest: str
    official_input_filename: str
    official_test_transforms: tuple[str, ...]
    sliding_window: tuple[int, int, int]
    official_device: str


KCL_VS_SEG_T1_MODEL_ID = 'kcl-bmeis-vs-seg-unet2d5-att-hard-t1'
KCL_VS_SEG_T1_TASK_VARIANT = 'vestibular-schwannoma-segmentation-t1'
KCL_VS_SEG_T1_CODE_COMMIT = '33410a2d44e3f57b4df1c3ed005e6d40c0824aa6'
KCL_VS_SEG_T1_WEIGHT_DIGEST = (
    '14b77d2b5f6d2d83bb8ac036e7ab2ef64d2d9c8a03db2c065a2a71fdc63eb123')
KCL_VS_SEG_T1_UPSTREAM_REQUIREMENTS_DIGEST = (
    '7ce0802b6e79cfbfa83b66f9c6a295a8f7d83e37edd70b449477913f96d42c77')
KCL_VS_SEG_T1_UPSTREAM_SPLIT_DIGEST = (
    '366b182e9cd3f842556a8abc8182da3fd7260b2b088f4d8ba0fe4a8dc1974365')
KCL_VS_SEG_T1_PREPROCESS_DIGEST = (
    '37c5e7785dabfdaf9cdcc0c3bab5cc01d80491ee29dfcf91569c56ae97ee4500')
KCL_VS_SEG_T1_POSTPROCESS_DIGEST = (
    'eb98af2cd0f1ea0aa1a5abdadd97c125ba86d9b2e915a67f465587893977467a')

KCL_VS_SEG_T1_SOURCE_IDENTITY = ModelSourceIdentity(
    upstream_repository='https://github.com/KCL-BMEIS/VS_Seg',
    code_commit=KCL_VS_SEG_T1_CODE_COMMIT,
    code_license='Apache-2.0',
    weights_doi='10.5281/zenodo.6323472',
    weights_file='UNet2d5_Att_Hard_T1_final.zip',
    weights_file_size=34377805,
    weights_file_md5='2fb744a616756c08519e79878326f8f8',
    weights_sha256=KCL_VS_SEG_T1_WEIGHT_DIGEST,
    weights_license='CC-BY-4.0',
    upstream_requirements_digest=KCL_VS_SEG_T1_UPSTREAM_REQUIREMENTS_DIGEST,
    official_input_filename='vs_gk_t1_refT1.nii.gz',
    official_test_transforms=(
        'LoadNiftid', 'AddChanneld', 'Orientationd(RAS)',
        'NormalizeIntensityd', 'ToTensord'),
    sliding_window=(384, 384, 64),
    official_device='cuda:0',
)


@dataclass(frozen=True)
class ModelAdmissionCard:
    """Immutable evidence snapshot for one fixed model/task combination."""

    model_id: str
    version: str
    role: str
    task: str
    anatomy: str
    modality: str
    required_sequences: tuple[str, ...]
    output_scope: str
    type_scope: TypeOutputScope
    weights: EvidenceState
    code: EvidenceState
    license: EvidenceState
    input_contract: EvidenceState
    patient_validation: EvidenceState
    negative_validation: EvidenceState
    ood_rejection: EvidenceState
    cpu_budget: EvidenceState
    task_compatibility: EvidenceState
    type_region_binding: EvidenceState
    automatic_execution: bool
    product_execution: bool
    source_identity: ModelSourceIdentity | None = None


@dataclass(frozen=True)
class AdmissionDecision:
    admitted: bool
    scope: str
    failed_gates: tuple[str, ...]


_DESCRIPTORS = (
    'model_id', 'version', 'role', 'task', 'anatomy', 'modality',
    'required_sequences', 'output_scope', 'type_scope',
)
_ENGINEERING_EVIDENCE = (
    'weights', 'code', 'license', 'input_contract', 'cpu_budget', 'task_compatibility',
)
_PRODUCT_EVIDENCE = ('patient_validation', 'negative_validation', 'ood_rejection')
_FALSEY_WORDS = {'', 'false', 'missing', 'none', 'not-established', 'unknown'}


def _value(card, field):
    if isinstance(card, ModelAdmissionCard):
        return getattr(card, field)
    if isinstance(card, Mapping):
        return card.get(field)
    return None


def _descriptor_is_known(field, value):
    if field == 'type_scope':
        return isinstance(value, TypeOutputScope)
    if field == 'required_sequences':
        return (isinstance(value, tuple) and len(value) > 0
                and all(isinstance(item, str)
                        and item.strip().lower() not in _FALSEY_WORDS for item in value))
    return isinstance(value, str) and value.strip().lower() not in _FALSEY_WORDS


def engineering_readiness_admission(card):
    """Check only fixed implementation, license, input and resource readiness."""
    failed = [field for field in _DESCRIPTORS
              if not _descriptor_is_known(field, _value(card, field))]
    failed.extend(field for field in _ENGINEERING_EVIDENCE
                  if _value(card, field) is not EvidenceState.VERIFIED)
    return AdmissionDecision(not failed, 'engineering-readiness', tuple(failed))


def product_execution_admission(card):
    """Require engineering readiness plus positive, negative and OOD validation.

    A pass authorizes only the fixed recorded product task.  It does not establish
    clinical generality beyond the card's evidence and scope.
    """
    failed = list(engineering_readiness_admission(card).failed_gates)
    failed.extend(field for field in _PRODUCT_EVIDENCE
                  if _value(card, field) is not EvidenceState.VERIFIED)
    failed.extend(field for field in ('automatic_execution', 'product_execution')
                  if _value(card, field) is not True)
    return AdmissionDecision(not failed, 'product-execution', tuple(failed))


def lesion_type_admission(card):
    """Apply the three hard gates for per-lesion tumor-type output.

    The gates are fixed usable weights, an explicit type-to-region contract,
    and patient-level validation with type plus spatial reference.
    """
    failed = list(product_execution_admission(card).failed_gates)
    type_scope = _value(card, 'type_scope')
    output_scope = _value(card, 'output_scope')
    if (_value(card, 'type_region_binding') is not EvidenceState.VERIFIED
            or type_scope is not TypeOutputScope.PER_LESION_TUMOR_TYPE
            or not isinstance(output_scope, str)
            or not output_scope.strip().lower().replace('_', '-').startswith('per-lesion ')):
        failed.append('type_region_binding')
    return AdmissionDecision(not failed, 'lesion-type', tuple(failed))


_CANDIDATE_EVIDENCE = ('weights', 'code', 'license', 'input_contract', 'task_compatibility')

_CANDIDATE_MASK_FIXED_PROVENANCE = {
    'origin': 'candidate-model', 'requires_review': True, 'auto_adopted': False,
}


def candidate_mask_admission(card):
    """Admit a model's output only as an unreviewed candidate mask a human must
    explicitly review and adopt before it can become the working result.

    This is a lower, separate bar from product_execution_admission: patient/
    negative/OOD validation and automatic_execution/product_execution are not
    required here, because nothing runs automatically and nothing is adopted
    automatically. It still requires weights/code/license/input_contract/
    task_compatibility to be actually VERIFIED, not merely HISTORICAL — a
    model once validated on an older codebase or weight snapshot is not
    treated as currently trustworthy without re-verification. It never
    authorizes autonomous execution and never touches type_scope — a
    tumor-type claim stays gated by the strictly higher lesion_type_admission,
    which callers must check on their own before ever writing a type field
    anywhere near this candidate's provenance.
    """
    failed = [field for field in _DESCRIPTORS
              if not _descriptor_is_known(field, _value(card, field))]
    failed.extend(field for field in _CANDIDATE_EVIDENCE
                  if _value(card, field) is not EvidenceState.VERIFIED)
    return AdmissionDecision(not failed, 'candidate-mask-review', tuple(failed))


def candidate_mask_provenance(card):
    """The fixed provenance a candidate-mask ingestion must carry, bound to one
    admitted card. Raises if the card does not pass candidate_mask_admission,
    so a provenance dict cannot be produced for a model that was refused.

    The result never contains a tumor-type field. It also never contains an
    'adopted' or 'active' flag set to true — callers must feed this straight
    into an AI-result-style read-only version (e.g. annotation_state's
    add_ai_result) and leave adoption as a distinct, explicit later action;
    this function does not perform or authorize that adoption itself.
    """
    decision = candidate_mask_admission(card)
    if not decision.admitted:
        raise ValueError(f'Candidate mask admission failed: {decision.failed_gates}')
    return {**_CANDIDATE_MASK_FIXED_PROVENANCE,
            'model_id': _value(card, 'model_id'), 'model_version': _value(card, 'version')}


def _source_identity_has(card, *fields):
    identity = _value(card, 'source_identity')
    if not isinstance(identity, ModelSourceIdentity):
        return False
    return all(bool(getattr(identity, field)) for field in fields)


_RECORD_CATEGORIES = {
    # docs/AGENT_SYNC.md 里程碑 D 执行包第 3 条列的六类记录，一一对应到既有字段：
    # 版本、来源分别落在卡片自身和 source_identity；输入序列要求落在
    # required_sequences+modality；预处理/空间变换落在 source_identity 的测试
    # transform 链和滑窗；输出身份落在 output_scope+type_scope。
    'input_sequence_requirements': lambda card: (
        _descriptor_is_known('required_sequences', _value(card, 'required_sequences'))
        and _descriptor_is_known('modality', _value(card, 'modality'))),
    'preprocessing': lambda card: _source_identity_has(card, 'official_input_filename',
                                                        'official_test_transforms'),
    'spatial_transform': lambda card: _source_identity_has(card, 'sliding_window',
                                                            'official_device'),
    'version': lambda card: _descriptor_is_known('version', _value(card, 'version')),
    'source': lambda card: _source_identity_has(
        card, 'upstream_repository', 'code_commit', 'code_license',
        'weights_doi', 'weights_sha256', 'weights_license'),
    'output_identity': lambda card: (
        _descriptor_is_known('output_scope', _value(card, 'output_scope'))
        and isinstance(_value(card, 'type_scope'), TypeOutputScope)),
}


def evidence_card_completeness(card):
    """Report which of the six record categories a candidate model's card
    actually carries (input-sequence requirements, preprocessing, spatial
    transform, version, source, output identity).

    This is a read-only audit, not an admission gate: it never mutates a
    card, never authorizes execution or ingestion, and never claims a
    category is complete beyond what the card's own recorded fields already
    state. A category being present here says the record exists and is
    internally consistent — it does not by itself mean the underlying
    weights/code have been independently re-verified in this session.
    """
    missing = tuple(name for name, present in _RECORD_CATEGORIES.items() if not present(card))
    return AdmissionDecision(not missing, 'evidence-card-completeness', missing)


_EXECUTION_REQUEST_EVIDENCE = ('weights', 'input_contract', 'patient_validation', 'cpu_budget')


def execution_request_admission(card):
    """Gate for whether an execution request may even be raised for a
    candidate model — not whether that request would be granted.

    docs/AGENT_SYNC.md milestone D item 4: only propose an execution request
    once weights, the input contract, patient-level validation and runtime-
    resource evidence are all established. This is deliberately narrower
    than product_execution_admission, which additionally requires code,
    license, task_compatibility, negative_validation, ood_rejection and the
    automatic_execution/product_execution flags — those remain the separate,
    stricter bar a request must still clear to be granted. A pass here is
    the minimum bar to ask, never authorization to run or adopt anything.
    """
    failed = [field for field in _DESCRIPTORS
              if not _descriptor_is_known(field, _value(card, field))]
    failed.extend(field for field in _EXECUTION_REQUEST_EVIDENCE
                  if _value(card, field) is not EvidenceState.VERIFIED)
    return AdmissionDecision(not failed, 'execution-request', tuple(failed))


BIOMEDPARSE_CARD = ModelAdmissionCard(
    model_id='microsoft-biomedparse-v2',
    version='historical-local-candidate',
    role='historical-research-candidate',
    task='text-conditioned brain MRI candidate segmentation',
    anatomy='brain',
    modality='MRI',
    required_sequences=('task-qualified brain MRI sequence',),
    output_scope='conditional candidate mask',
    type_scope=TypeOutputScope.NO_PREDICTION,
    weights=EvidenceState.HISTORICAL,
    code=EvidenceState.HISTORICAL,
    license=EvidenceState.NOT_ESTABLISHED,
    input_contract=EvidenceState.VERIFIED,
    patient_validation=EvidenceState.NOT_ESTABLISHED,
    negative_validation=EvidenceState.NOT_ESTABLISHED,
    ood_rejection=EvidenceState.NOT_ESTABLISHED,
    cpu_budget=EvidenceState.HISTORICAL,
    task_compatibility=EvidenceState.NOT_ESTABLISHED,
    type_region_binding=EvidenceState.NOT_ESTABLISHED,
    automatic_execution=False,
    product_execution=False,
)


VS_SEG_CARD = ModelAdmissionCard(
    model_id=KCL_VS_SEG_T1_MODEL_ID,
    version=KCL_VS_SEG_T1_CODE_COMMIT,
    role='conditional-research-candidate',
    task='vestibular schwannoma mask segmentation from confirmed contrast-enhanced T1-weighted MRI',
    anatomy='brain/internal auditory canal',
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
    # P4 核查已确认该固定权重与产品适配器在已确认 ceT1 MRI 上产出条件性二值候选蒙版
    # （worker-contract-probe-result.json + product-adapter-monai-crosscheck.json
    # + 44/45 held-out 病例 source_grid_restore_verified=True），故允许作为待人工复核的
    # 只读候选图层接入（candidate_mask_admission 通过）；cpu_budget/patient/negative/OOD
    # 仍未完备，engineering_readiness / execution_request / product_execution / lesion_type
    # 全部保持拒绝。
    task_compatibility=EvidenceState.VERIFIED,
    type_region_binding=EvidenceState.NOT_ESTABLISHED,
    automatic_execution=False,
    product_execution=False,
    source_identity=KCL_VS_SEG_T1_SOURCE_IDENTITY,
)


# The fixed KCL T1 identity below is intentionally independent from the
# BiomedParse result/cache schema.  These gates load no model and run no Qt.
@dataclass(frozen=True)
class SourceBinding:
    study_instance_uid: str
    series_instance_uid: str
    source_digest: str
    geometry_digest: str
    ordered_sop_digest: str


@dataclass(frozen=True)
class ModelSpaceContract:
    input_filename: str
    transforms: tuple[str, ...]
    model_axis_codes: str
    sliding_window: tuple[int, int, int]


OFFICIAL_VS_T1_MODEL_SPACE = ModelSpaceContract(
    input_filename='vs_gk_t1_refT1.nii.gz',
    transforms=('LoadNiftid', 'AddChanneld', 'Orientationd(RAS)',
                'NormalizeIntensityd', 'ToTensord'),
    model_axis_codes='RAS',
    sliding_window=(384, 384, 64),
)


@dataclass(frozen=True)
class VST1Request:
    task_variant: str
    model_id: str
    source_binding: SourceBinding
    sequence_evidence: object
    model_space: ModelSpaceContract


@dataclass(frozen=True)
class VSQualificationDecision:
    qualified: bool
    scope: str
    failed_gates: tuple[str, ...]
    source_binding: SourceBinding | None = None


def _binding_complete(binding):
    return (isinstance(binding, SourceBinding)
            and isinstance(binding.study_instance_uid, str)
            and bool(binding.study_instance_uid.strip())
            and isinstance(binding.series_instance_uid, str)
            and bool(binding.series_instance_uid.strip())
            and all(isinstance(value, str) and _SHA256_RE.fullmatch(value)
                    for value in (binding.source_digest,
                                  binding.geometry_digest,
                                  binding.ordered_sop_digest)))


def _canonical_digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':'),
                         allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def project_source_key(binding, geometry):
    """Derive the same source key from validated project metadata online or offline."""
    if geometry is None or binding['modality'] != 'MR':
        return None
    return SourceBinding(binding['study_uid'], binding['series_uid'], binding['digest'],
                         _canonical_digest(geometry),
                         _canonical_digest([frame['sop'] for frame in binding['frames']]))


def qualify_vs_t1_source(series):
    """Rebuild a real ``SeriesVolume`` and derive its immutable VS source key."""
    # Local import keeps the admission module independent of the DICOM loader at
    # import time while still requiring the loader's concrete product type here.
    from study_data import SeriesVolume

    failed = []
    if not isinstance(series, SeriesVolume):
        return VSQualificationDecision(
            False, 'vs-t1-source-qualification', ('series_volume',))
    try:
        rebuilt = SeriesVolume.from_datasets(series.datasets)
    except (AttributeError, TypeError, ValueError):
        return VSQualificationDecision(
            False, 'vs-t1-source-qualification', ('series_rebuild',))
    if series.modality != 'MR' or rebuilt.modality != 'MR':
        failed.append('modality')
    if (rebuilt.affine is None or rebuilt.geometry_binding is None
            or series.affine is None or series.geometry_binding is None):
        failed.append('geometry')
    if (rebuilt.source_binding is None
            or rebuilt.source_binding.get('digest') is None):
        failed.append('source_binding')
    if (not np.array_equal(series.volume, rebuilt.volume)
            or series.source_binding != rebuilt.source_binding
            or not np.array_equal(series.affine, rebuilt.affine)
            or series.geometry_binding != rebuilt.geometry_binding):
        failed.append('series_rebuild')
    if failed:
        return VSQualificationDecision(
            False, 'vs-t1-source-qualification', tuple(dict.fromkeys(failed)))
    binding = project_source_key(rebuilt.source_binding, rebuilt.geometry_binding)
    return VSQualificationDecision(
        True, 'vs-t1-source-qualification', (), binding)


def qualify_vs_t1_request(request, series):
    """Qualify static request/source evidence without authorizing execution."""
    failed = []
    if not isinstance(request, VST1Request):
        return VSQualificationDecision(False, 'vs-t1-request-qualification', ('request',))
    source_decision = qualify_vs_t1_source(series)
    binding = source_decision.source_binding
    failed.extend(source_decision.failed_gates)
    if request.task_variant != KCL_VS_SEG_T1_TASK_VARIANT:
        failed.append('task_variant')
    if request.model_id != KCL_VS_SEG_T1_MODEL_ID:
        failed.append('model_id')
    if (not _binding_complete(binding)
            or not _binding_complete(request.source_binding)
            or request.source_binding != binding):
        failed.append('source_binding')
    if not qualify_contrast_enhanced_t1(
            request.sequence_evidence, binding).qualified:
        failed.append('sequence_evidence')
    if request.model_space != OFFICIAL_VS_T1_MODEL_SPACE:
        failed.append('model_space')
    return VSQualificationDecision(
        not failed, 'vs-t1-request-qualification', tuple(dict.fromkeys(failed)), binding)


def admit_vs_t1_execution(request, series):
    """Execution remains closed until a CPU adapter/runtime is verified."""
    qualification = qualify_vs_t1_request(request, series)
    failed = [*qualification.failed_gates, 'engineering_runtime_not_ready']
    return AdmissionDecision(False, 'vs-t1-execution', tuple(dict.fromkeys(failed)))


def vs_request_digest(request):
    """Digest the complete fixed request, including sequence/source evidence."""
    if not isinstance(request, VST1Request):
        return None
    evidence = request.sequence_evidence
    if not isinstance(evidence, MRISequenceEvidence):
        return None
    return _canonical_digest({
        'task_variant': request.task_variant,
        'model_id': request.model_id,
        'source_binding': asdict(request.source_binding),
        'sequence_evidence': {
            'state': evidence.state.value if isinstance(
                evidence.state, SequenceEvidenceState) else evidence.state,
            'sequence': evidence.sequence,
            'basis': evidence.basis,
            'record_digest': evidence.record_digest,
            'source_binding': asdict(evidence.source_binding)
            if isinstance(evidence.source_binding, SourceBinding) else None,
        },
        'model_space': asdict(request.model_space),
    })


RECOVERED_VS_MANIFEST_SHA256 = (
    '63a89bc19de19a4c43a6bddae1e92c44a70892b8b10554caca31b4c9f78fd1d0'
)
RECOVERED_VS_SERIES_SOURCE_DIGESTS = {
    'VS-SEG-002': '46eef3b0a3cd9d766226ac1bec613c0059ff714c5ebcacdbbcabfe515a3ab608',
    'VS-SEG-003': '2017178bbb15aee67667cd0b44fb05d8b0aae3911f6f761ea565de36943f1028',
}
AUTHOR_TEST_MANIFEST_SHA256 = (
    '0036df58de6b8648be14cd18b7368941038b926a96d2ed19e5debceb075e612c'
)
AUTHOR_TEST_PAIRING_SHA256 = (
    'd9cd68a0d7f28391995c0bfe31b8dd6b6a4896cf767a2010d551659ea3b67581'
)


def _load_verified_json_dict(path: Path, expected_sha256: str) -> dict | None:
    try:
        if not path.is_file() or path.is_symlink():
            return None
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected_sha256:
            return None
        payload = json.loads(raw.decode('utf-8'))
        return payload if isinstance(payload, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def lookup_confirmed_vs_t1_sequence_evidence(
    series,
    *,
    manifest_root=None,
    allow_quarantined_training_overlap=False,
):
    """Resolve confirmed ceT1 sequence evidence from SHA-256-pinned local source manifests.

    By default (`allow_quarantined_training_overlap=False`), only the 46 held-out
    author test cases (`VS-SEG-202..250`) in `vs-seg-test-20260923` are eligible,
    while training-overlap cases (`VS-SEG-001/002/003`) remain quarantined.
    Never infers sequence identity from DICOM ``SeriesDescription`` or
    ``ContrastBolusAgent`` alone; verifies manifest file SHA-256, UID, modality,
    frame count, SeriesDescription, PatientID, and geometry/pixel bindings.
    """
    source_decision = qualify_vs_t1_source(series)
    if not source_decision.qualified or source_decision.source_binding is None:
        return None
    binding = source_decision.source_binding
    datasets = getattr(series, 'datasets', ()) or ()
    slice_count = len(datasets)
    ds0 = datasets[0] if slice_count > 0 else None
    actual_desc = str(getattr(ds0, 'SeriesDescription', '') or '') if ds0 is not None else ''
    actual_pid = str(getattr(ds0, 'PatientID', '') or '') if ds0 is not None else ''
    actual_for_uid = str(getattr(ds0, 'FrameOfReferenceUID', '') or '') if ds0 is not None else ''
    vol_shape = tuple(getattr(getattr(series, 'volume', None), 'shape', ()) or ())

    root = (
        Path(manifest_root).expanduser().resolve()
        if manifest_root is not None
        else Path(__file__).resolve().parent / 'Annotation_Projects'
    )

    if allow_quarantined_training_overlap:
        recovered_manifest = _load_verified_json_dict(
            root / 'recovered_vestibular_schwannoma_cases' / 'manifest.json',
            RECOVERED_VS_MANIFEST_SHA256,
        )
        if (isinstance(recovered_manifest, dict)
                and recovered_manifest.get('source') == 'TCIA NBIA Vestibular-Schwannoma-SEG'
                and isinstance(recovered_manifest.get('cases'), list)):
            for entry in recovered_manifest['cases']:
                if not isinstance(entry, dict):
                    continue
                patient_id = entry.get('patient_id')
                expected_source_digest = RECOVERED_VS_SERIES_SOURCE_DIGESTS.get(patient_id)
                if (entry.get('series_instance_uid') == binding.series_instance_uid
                        and entry.get('modality') == 'MR'
                        and entry.get('frames') == slice_count
                        and entry.get('series_description') == actual_desc
                        and patient_id == actual_pid
                        and expected_source_digest is not None
                        and binding.source_digest == expected_source_digest
                        and isinstance(entry.get('archive_sha256'), str)
                        and _SHA256_RE.fullmatch(entry['archive_sha256'])):
                    record_digest = _canonical_digest({
                        'manifest_schema': 'recovered-vestibular-schwannoma-cases-v1',
                        'manifest_sha256': RECOVERED_VS_MANIFEST_SHA256,
                        'source': recovered_manifest['source'],
                        'case': entry,
                        'source_binding': asdict(binding),
                    })
                    evidence = MRISequenceEvidence(
                        state=SequenceEvidenceState.CONFIRMED,
                        sequence=_CONFIRMED_T1,
                        basis='source-manifest',
                        record_digest=record_digest,
                        source_binding=binding,
                    )
                    if qualify_contrast_enhanced_t1(evidence, binding).qualified:
                        return evidence

    test_dir = root / 'vs-seg-test-20260923'
    test_manifest = _load_verified_json_dict(
        test_dir / 'manifest.json', AUTHOR_TEST_MANIFEST_SHA256
    )
    test_pairing = _load_verified_json_dict(
        test_dir / 'pairing.json', AUTHOR_TEST_PAIRING_SHA256
    )
    if (isinstance(test_manifest, dict)
            and isinstance(test_pairing, dict)
            and test_manifest.get('complete') is True
            and test_manifest.get('author_repository_commit') == KCL_VS_SEG_T1_CODE_COMMIT
            and test_manifest.get('author_split_sha256') == KCL_VS_SEG_T1_UPSTREAM_SPLIT_DIGEST
            and test_pairing.get('author_split_sha256') == KCL_VS_SEG_T1_UPSTREAM_SPLIT_DIGEST
            and isinstance(test_manifest.get('downloads'), list)
            and isinstance(test_pairing.get('cases'), list)):
        pairing_by_case = {
            c.get('case_number'): c
            for c in test_pairing['cases']
            if isinstance(c, dict) and isinstance(c.get('case_number'), int)
        }
        for dl in test_manifest['downloads']:
            if not isinstance(dl, dict):
                continue
            if (dl.get('series_instance_uid') == binding.series_instance_uid
                    and dl.get('modality') == 'MR'
                    and dl.get('status') == 'downloaded_and_verified'
                    and dl.get('tcia_file_md5_verified') is True
                    and dl.get('zip_crc_verified') is True
                    and dl.get('dicom_count') == slice_count
                    and dl.get('image_count') == slice_count
                    and dl.get('series_description') == actual_desc):
                paired = pairing_by_case.get(dl.get('case_number'))
                t1_info = paired.get('t1') if isinstance(paired, dict) else None
                t1_geom = t1_info.get('geometry') if isinstance(t1_info, dict) else None
                rows_cols = t1_geom.get('rows_columns') if isinstance(t1_geom, dict) else None
                if (isinstance(t1_info, dict)
                        and isinstance(t1_geom, dict)
                        and isinstance(rows_cols, list)
                        and len(rows_cols) == 2
                        and t1_info.get('series_instance_uid') == binding.series_instance_uid
                        and t1_info.get('sop_instance_count') == slice_count
                        and t1_info.get('series_description') == actual_desc
                        and t1_geom.get('patient_id') == actual_pid
                        and t1_geom.get('frame_of_reference_uid') == actual_for_uid
                        and t1_geom.get('slice_count') == slice_count
                        and vol_shape == (slice_count, int(rows_cols[0]), int(rows_cols[1]))):
                    record_digest = _canonical_digest({
                        'manifest_schema': 'vs-seg-test-20260923-v1',
                        'manifest_sha256': AUTHOR_TEST_MANIFEST_SHA256,
                        'pairing_sha256': AUTHOR_TEST_PAIRING_SHA256,
                        'author_split_sha256': KCL_VS_SEG_T1_UPSTREAM_SPLIT_DIGEST,
                        'download': dl,
                        't1': t1_info,
                        'source_binding': asdict(binding),
                    })
                    evidence = MRISequenceEvidence(
                        state=SequenceEvidenceState.CONFIRMED,
                        sequence=_CONFIRMED_T1,
                        basis='source-manifest',
                        record_digest=record_digest,
                        source_binding=binding,
                    )
                    if qualify_contrast_enhanced_t1(evidence, binding).qualified:
                        return evidence
    return None


def build_confirmed_vs_t1_request(
    series,
    *,
    manifest_root=None,
    allow_quarantined_training_overlap=False,
):
    """Build a qualified ``VST1Request`` when the series has verified ceT1 manifest evidence."""
    evidence = lookup_confirmed_vs_t1_sequence_evidence(
        series,
        manifest_root=manifest_root,
        allow_quarantined_training_overlap=allow_quarantined_training_overlap,
    )
    if evidence is None or evidence.source_binding is None:
        return None
    request = VST1Request(
        task_variant=KCL_VS_SEG_T1_TASK_VARIANT,
        model_id=KCL_VS_SEG_T1_MODEL_ID,
        source_binding=evidence.source_binding,
        sequence_evidence=evidence,
        model_space=OFFICIAL_VS_T1_MODEL_SPACE,
    )
    if not qualify_vs_t1_request(request, series).qualified:
        return None
    return request


def default_vs_t1_candidate_identity_provider(
    series,
    *,
    manifest_root=None,
    allow_quarantined_training_overlap=False,
):
    """Default workstation provider returning ``(VS_SEG_CARD, VST1Request)`` only for
    held-out confirmed ceT1 series recorded in SHA-256-verified local manifests.

    Training-overlap cases (`VS-SEG-001/002/003`) and any unconfirmed or external
    DICOM series return ``None`` by default so candidate loading fails closed.
    """
    if not candidate_mask_admission(VS_SEG_CARD).admitted:
        return None
    request = build_confirmed_vs_t1_request(
        series,
        manifest_root=manifest_root,
        allow_quarantined_training_overlap=allow_quarantined_training_overlap,
    )
    if request is None:
        return None
    return VS_SEG_CARD, request


@dataclass(frozen=True)
class SpatialTrace:
    source_axis_codes: str
    source_array_axes: str
    model_axis_codes: str
    model_array_axes: str
    output_axis_codes: str
    output_array_axes: str
    source_shape: tuple[int, int, int]
    model_shape: tuple[int, int, int]
    output_shape: tuple[int, int, int]
    source_to_model_affine_digest: str
    model_to_source_affine_digest: str
    left_right_preserved: bool


@dataclass(frozen=True)
class VSResultIdentity:
    model_id: str
    code_commit: str
    weight_digest: str
    upstream_requirements_digest: str
    task_variant: str
    preprocess_digest: str
    postprocess_digest: str
    request_digest: str
    source_binding: SourceBinding
    mask_digest: str
    mask_shape: tuple[int, int, int]
    mask_dtype: str
    spatial_trace: SpatialTrace
    output_kind: str
    type_status: str
    type_scope: str
    type_prediction: object


@dataclass(frozen=True)
class ResultDecision:
    accepted: bool
    failed_gates: tuple[str, ...]


def _result_value(record, field):
    if isinstance(record, Mapping):
        return record.get(field)
    return getattr(record, field, None)


def _has_result_field(record, field):
    if isinstance(record, Mapping):
        return field in record
    return hasattr(record, field)


def _valid_shape(value):
    return (isinstance(value, tuple) and len(value) == 3
            and all(isinstance(item, int) and not isinstance(item, bool) and item > 0
                    for item in value))


def _valid_spatial_trace(trace, source_shape=None):
    return (isinstance(trace, SpatialTrace)
            and trace.source_axis_codes == 'LPS'
            and trace.source_array_axes == 'zyx'
            and trace.model_axis_codes == 'RAS'
            and trace.model_array_axes == 'xyz'
            and trace.output_axis_codes == 'LPS'
            and trace.output_array_axes == 'zyx'
            and _valid_shape(trace.source_shape)
            and _valid_shape(trace.model_shape)
            and _valid_shape(trace.output_shape)
            and trace.output_shape == trace.source_shape
            and (source_shape is None or trace.source_shape == tuple(source_shape))
            and bool(_SHA256_RE.fullmatch(trace.source_to_model_affine_digest))
            and bool(_SHA256_RE.fullmatch(trace.model_to_source_affine_digest))
            and trace.left_right_preserved is True)


_RESULT_IDENTITY = {
    'model_id': KCL_VS_SEG_T1_MODEL_ID,
    'code_commit': KCL_VS_SEG_T1_CODE_COMMIT,
    'weight_digest': KCL_VS_SEG_T1_WEIGHT_DIGEST,
    'upstream_requirements_digest': KCL_VS_SEG_T1_UPSTREAM_REQUIREMENTS_DIGEST,
    'task_variant': KCL_VS_SEG_T1_TASK_VARIANT,
    'preprocess_digest': KCL_VS_SEG_T1_PREPROCESS_DIGEST,
    'postprocess_digest': KCL_VS_SEG_T1_POSTPROCESS_DIGEST,
}


def _actual_mask_digest(mask):
    return hashlib.sha256(np.ascontiguousarray(mask).tobytes()).hexdigest()


def validate_vs_result(result, request, series, mask):
    """Recompute source/request/mask identity; keep runtime adapter gate closed."""
    failed = []
    for field in VSResultIdentity.__dataclass_fields__:
        if not _has_result_field(result, field):
            failed.append(field)
    qualification = qualify_vs_t1_request(request, series)
    if not qualification.qualified:
        failed.extend(qualification.failed_gates)
    for field, expected in _RESULT_IDENTITY.items():
        if _result_value(result, field) != expected:
            failed.append(field)
    source_binding = _result_value(result, 'source_binding')
    if (not _binding_complete(source_binding)
            or source_binding != qualification.source_binding):
        failed.append('source_binding')
    expected_request_digest = vs_request_digest(request)
    if (expected_request_digest is None
            or _result_value(result, 'request_digest') != expected_request_digest):
        failed.append('request_digest')
    source_shape = getattr(getattr(series, 'volume', None), 'shape', None)
    if not _valid_spatial_trace(_result_value(result, 'spatial_trace'), source_shape):
        failed.append('spatial_trace')
    if not isinstance(mask, np.ndarray):
        failed.append('mask')
    else:
        if source_shape is None or mask.shape != tuple(source_shape):
            failed.append('mask_shape')
        if mask.dtype != np.uint8 or _result_value(result, 'mask_dtype') != 'uint8':
            failed.append('mask_dtype')
        if not np.all((mask == 0) | (mask == 1)):
            failed.append('mask_binary')
        if tuple(_result_value(result, 'mask_shape') or ()) != mask.shape:
            failed.append('mask_shape')
        if _result_value(result, 'mask_digest') != _actual_mask_digest(mask):
            failed.append('mask_digest')
    if _result_value(result, 'output_kind') != 'binary-mask':
        failed.append('output_kind')
    if (_result_value(result, 'type_status') != 'unknown'
            or _result_value(result, 'type_scope') != 'no-prediction'
            or _result_value(result, 'type_prediction') is not None):
        failed.append('type_status')
    # Static fields and actual source/mask checks cannot prove the unimplemented
    # source→RAS→source adapter or its left/right roundtrip.
    failed.append('runtime_adapter_not_verified')
    return ResultDecision(not failed, tuple(dict.fromkeys(failed)))


@dataclass(frozen=True)
class VSEvaluationEvidence:
    case_ids: tuple[str, ...]
    evidence_role: str
    upstream_split_digest: str


_KNOWN_TRAINING_CASES = frozenset({
    'VS-SEG-001', 'VS-SEG-002', 'VS-SEG-003',
    'VS_GK_1', 'VS_GK_2', 'VS_GK_3',
})


def validate_vs_evaluation_evidence(evidence):
    """Keep official training-overlap cases out of independent-performance claims."""
    if not isinstance(evidence, VSEvaluationEvidence):
        return ResultDecision(False, ('evaluation_evidence',))
    failed = []
    if (not isinstance(evidence.case_ids, tuple) or not evidence.case_ids
            or not all(isinstance(case, str) and case.strip()
                       for case in evidence.case_ids)):
        failed.append('case_ids')
    normalized = {case.strip().upper().replace('_', '-')
                  for case in evidence.case_ids if isinstance(case, str)}
    training_overlap = bool(normalized & {
        case.replace('_', '-') for case in _KNOWN_TRAINING_CASES})
    if evidence.evidence_role == 'training-overlap-quarantine':
        if (not training_overlap
                or len(normalized) != len(normalized & {
                    case.replace('_', '-') for case in _KNOWN_TRAINING_CASES})):
            failed.append('training_overlap')
        if evidence.upstream_split_digest != KCL_VS_SEG_T1_UPSTREAM_SPLIT_DIGEST:
            failed.append('upstream_split_digest')
    elif evidence.evidence_role == 'independent-performance':
        if training_overlap:
            failed.append('training_overlap')
        failed.append('independent_cohort_not_established')
    else:
        failed.append('evidence_role')
    return ResultDecision(not failed, tuple(dict.fromkeys(failed)))


@dataclass(frozen=True)
class BoundCandidateMask:
    """Verified, source-bound, read-only lesion candidate mask for product review."""

    mask_zyx: np.ndarray
    source_binding: SourceBinding
    source_binding_dict: dict
    geometry_binding: dict
    affine_lps: np.ndarray
    model_id: str
    model_version: str
    weights_sha256: str
    task_variant: str
    request_digest: str
    dicom_rescale_digest: str
    preprocess_digest: str
    postprocess_digest: str
    mask_sha256: str
    result_identity: str
    type_status: str
    type_scope: str
    type_prediction: None
    provenance: dict
    candidate_origin: str = 'attested_vs_t1_worker'


_PROHIBITED_CANDIDATE_TYPE_KEYS = frozenset({
    'tumor_type', 'study_signal', 'study_scores', 'prompt_name',
    'target_name', 'segmentation_target_name', 'predicted_tumor_type',
})

_PROHIBITED_CANDIDATE_ORIGINS = frozenset({
    'reference-mask-fixture', 'reference_mask_fixture',
    'ground-truth', 'ground_truth', 'rtstruct', 'rtstruct-reference',
    'manual', 'working-manual', 'synthetic-fixture', 'synthetic_fixture',
    'fixture',
})
_ALLOWED_CANDIDATE_ORIGINS = frozenset({
    'attested_vs_t1_worker', 'candidate-model',
})

_PROHIBITED_TYPE_SOURCES = frozenset({
    'study_signal', 'study_level_max_score', 'prompt_name',
    'segmentation_target_name', 'target_name',
})


def _coerce_source_binding(value):
    if isinstance(value, SourceBinding):
        return value
    if isinstance(value, Mapping):
        try:
            return SourceBinding(
                study_instance_uid=value.get('study_instance_uid', ''),
                series_instance_uid=value.get('series_instance_uid', ''),
                source_digest=value.get('source_digest', ''),
                geometry_digest=value.get('geometry_digest', ''),
                ordered_sop_digest=value.get('ordered_sop_digest', ''),
            )
        except TypeError:
            return None
    return None


def qualify_bound_candidate_mask(card, candidate, series, *, request=None, prepared=None):
    """Verify candidate_mask_admission, result-identity separation, and full
    source/geometry/model/preprocess binding before a candidate enters StudyDocument.

    Refuses:
    - Any card failing ``candidate_mask_admission(card)``
    - ``study_signal`` or ``lesion_type_prediction`` smuggled as a candidate mask
    - Any tumor-type claim (study-level top score, prompt text, or segmentation
      target name such as 'vestibular schwannoma')
    - Unbound NIfTI/NPZ arrays or dicts that match only by case/patient name or shape
    - Any mismatch in ``SourceBinding``, ``geometry_binding``/``affine_lps``,
      ``model_id``, ``model_version``, ``weights_sha256``, ``request_digest``,
      ``dicom_rescale_digest``, ``preprocess_digest``, or ``postprocess_digest``.
    """
    from copy import deepcopy

    failed = []
    card_decision = candidate_mask_admission(card)
    if not card_decision.admitted:
        failed.extend(card_decision.failed_gates or ('candidate_mask_admission',))

    source_decision = qualify_vs_t1_source(series)
    if not source_decision.qualified or source_decision.source_binding is None:
        failed.extend(source_decision.failed_gates or ('source_qualification',))

    if request is None and prepared is None:
        # 没有请求/预处理身份依据时，摘要只能自证，不得当作已验证。
        failed.append('request_identity_missing')

    if request is not None:
        req_decision = qualify_vs_t1_request(request, series)
        if not req_decision.qualified:
            failed.extend(req_decision.failed_gates or ('request_qualification',))
        if getattr(request, 'model_id', None) != _value(card, 'model_id'):
            failed.append('model_id')

    if candidate is None or isinstance(candidate, (str, bytes)) or hasattr(candidate, '__fspath__'):
        failed.extend(('unbound_nifti_or_shape_only', 'source_binding'))
        raise CandidateAdmissionError(failed)

    result_identity = _result_value(candidate, 'result_identity')
    if result_identity is None:
        result_identity = RESULT_IDENTITY_LESION_CANDIDATE_MASK
    if result_identity == RESULT_IDENTITY_STUDY_SIGNAL:
        failed.append('study_signal_not_a_mask')
    elif result_identity != RESULT_IDENTITY_LESION_CANDIDATE_MASK:
        failed.append('result_identity')

    for bad_key in _PROHIBITED_CANDIDATE_TYPE_KEYS:
        if _has_result_field(candidate, bad_key) and _result_value(candidate, bad_key) is not None:
            failed.append('unadmitted_type_claim')
            break

    cand_origin = _result_value(candidate, 'candidate_origin')
    cand_source = _result_value(candidate, 'source')
    cand_prov = _result_value(candidate, 'provenance')
    prov_source = cand_prov.get('source') if isinstance(cand_prov, Mapping) else None
    prov_origin = cand_prov.get('candidate_origin') if isinstance(cand_prov, Mapping) else None
    for origin_val in (cand_origin, cand_source, prov_source, prov_origin):
        if isinstance(origin_val, str) and origin_val.strip().lower() in _PROHIBITED_CANDIDATE_ORIGINS:
            failed.append('non_worker_candidate_origin')
            break
    if not isinstance(cand_origin, str) or cand_origin not in _ALLOWED_CANDIDATE_ORIGINS:
        failed.append('non_worker_candidate_origin')

    type_status = _result_value(candidate, 'type_status')
    if type_status is None:
        type_status = 'unknown'
    type_scope = _result_value(candidate, 'type_scope')
    if type_scope is None:
        type_scope = TypeOutputScope.NO_PREDICTION.value
    if isinstance(type_scope, TypeOutputScope):
        type_scope = type_scope.value
    type_prediction = _result_value(candidate, 'type_prediction')
    if (type_status != 'unknown'
            or type_scope != TypeOutputScope.NO_PREDICTION.value
            or type_prediction is not None):
        failed.append('unadmitted_type_claim')

    if (_has_result_field(candidate, 'requires_review')
            and _result_value(candidate, 'requires_review') is not True):
        failed.append('requires_review')
    if (_has_result_field(candidate, 'auto_adopted')
            and _result_value(candidate, 'auto_adopted') is not False):
        failed.append('auto_adopted')

    raw_binding = _result_value(candidate, 'source_binding')
    candidate_binding = _coerce_source_binding(raw_binding)
    if not _binding_complete(candidate_binding):
        if (_has_result_field(candidate, 'case_id')
                or _has_result_field(candidate, 'patient_id')
                or _has_result_field(candidate, 'nifti_path')):
            failed.append('unbound_nifti_or_shape_only')
        failed.append('source_binding')
    elif source_decision.source_binding is not None and candidate_binding != source_decision.source_binding:
        failed.append('source_binding')

    if _has_result_field(candidate, 'source_binding_dict'):
        sb_dict = _result_value(candidate, 'source_binding_dict')
        if sb_dict is not None and sb_dict != getattr(series, 'source_binding', None):
            failed.append('source_binding')

    if _has_result_field(candidate, 'geometry_binding'):
        geom_dict = _result_value(candidate, 'geometry_binding')
        if geom_dict is not None and geom_dict != getattr(series, 'geometry_binding', None):
            failed.append('geometry_binding')

    affine_lps = _result_value(candidate, 'affine_lps')
    if affine_lps is None:
        failed.append('geometry_binding')
    else:
        affine_arr = np.asarray(affine_lps, dtype=np.float64)
        series_affine = getattr(series, 'affine', None)
        if (series_affine is None or affine_arr.shape != (4, 4)
                or not np.all(np.isfinite(affine_arr))
                or not np.array_equal(affine_arr, series_affine)):
            failed.append('geometry_binding')

    expected_model_id = _value(card, 'model_id')
    expected_version = _value(card, 'version')
    cand_model_id = _result_value(candidate, 'model_id')
    cand_version = _result_value(candidate, 'model_version')
    if not isinstance(cand_model_id, str) or cand_model_id != expected_model_id:
        failed.append('model_id')
    if not isinstance(cand_version, str) or cand_version != expected_version:
        failed.append('model_version')

    card_identity = _value(card, 'source_identity')
    expected_weights_sha = (
        card_identity.weights_sha256
        if isinstance(card_identity, ModelSourceIdentity) and card_identity.weights_sha256
        else KCL_VS_SEG_T1_WEIGHT_DIGEST
    )
    cand_weights_sha = _result_value(candidate, 'weights_sha256')
    if (not isinstance(cand_weights_sha, str) or not _SHA256_RE.fullmatch(cand_weights_sha)
            or cand_weights_sha != expected_weights_sha):
        failed.append('weights_sha256')

    expected_task_variant = (
        request.task_variant if isinstance(request, VST1Request) else KCL_VS_SEG_T1_TASK_VARIANT
    )
    cand_task_variant = _result_value(candidate, 'task_variant')
    if not isinstance(cand_task_variant, str) or not cand_task_variant.strip():
        failed.append('task_variant')
    elif cand_task_variant != expected_task_variant:
        failed.append('task_variant')

    req_digest = _result_value(candidate, 'request_digest')
    expected_req_digest = (
        vs_request_digest(request) if request is not None
        else getattr(prepared, 'request_digest', None)
    )
    if (not isinstance(req_digest, str) or not _SHA256_RE.fullmatch(req_digest)
            or expected_req_digest is None or req_digest != expected_req_digest):
        failed.append('request_digest')

    rescale_digest = _result_value(candidate, 'dicom_rescale_digest')
    if not isinstance(rescale_digest, str) or not _SHA256_RE.fullmatch(rescale_digest):
        failed.append('dicom_rescale_digest')
    else:
        from vs_seg_t1_adapter import VSInputRejected, _identity_mr_rescale_digest
        try:
            actual_rescale_digest = _identity_mr_rescale_digest(series)
        except VSInputRejected as exc:
            failed.extend(exc.failed_gates)
            actual_rescale_digest = None
        if actual_rescale_digest is not None and rescale_digest != actual_rescale_digest:
            failed.append('dicom_rescale_digest')
        if prepared is not None and rescale_digest != getattr(prepared, 'dicom_rescale_digest', None):
            failed.append('dicom_rescale_digest')

    if prepared is not None:
        if getattr(prepared, 'source_binding', None) != source_decision.source_binding:
            failed.append('source_binding')

    preprocess_digest = _result_value(candidate, 'preprocess_digest')
    postprocess_digest = _result_value(candidate, 'postprocess_digest')
    if not isinstance(preprocess_digest, str) or not _SHA256_RE.fullmatch(preprocess_digest):
        failed.append('preprocess_digest')
    elif expected_model_id == KCL_VS_SEG_T1_MODEL_ID and preprocess_digest != KCL_VS_SEG_T1_PREPROCESS_DIGEST:
        failed.append('preprocess_digest')
    if not isinstance(postprocess_digest, str) or not _SHA256_RE.fullmatch(postprocess_digest):
        failed.append('postprocess_digest')
    elif expected_model_id == KCL_VS_SEG_T1_MODEL_ID and postprocess_digest != KCL_VS_SEG_T1_POSTPROCESS_DIGEST:
        failed.append('postprocess_digest')

    mask = _result_value(candidate, 'mask_zyx')
    if mask is None:
        mask = _result_value(candidate, 'mask')
    series_shape = getattr(getattr(series, 'volume', None), 'shape', None)
    if not isinstance(mask, np.ndarray):
        failed.append('mask_zyx')
    else:
        if mask.dtype != np.uint8:
            failed.append('mask_dtype')
        if mask.ndim != 3 or series_shape is None or tuple(mask.shape) != tuple(series_shape):
            failed.append('mask_shape')
        if not np.all((mask == 0) | (mask == 1)):
            failed.append('binary_mask')
        if (_has_result_field(candidate, 'source_shape_zyx')
                and tuple(_result_value(candidate, 'source_shape_zyx') or ()) != tuple(mask.shape)):
            failed.append('mask_shape')

    if failed:
        raise CandidateAdmissionError(failed)

    mask_copy = np.ascontiguousarray(mask, dtype=np.uint8).copy()
    mask_copy.flags.writeable = False
    affine_copy = np.asarray(series.affine, dtype=np.float64).copy()
    affine_copy.flags.writeable = False
    mask_sha = _actual_mask_digest(mask_copy)
    if (_has_result_field(candidate, 'mask_sha256')
            and _result_value(candidate, 'mask_sha256') is not None
            and _result_value(candidate, 'mask_sha256') != mask_sha):
        raise CandidateAdmissionError(('mask_sha256',))

    base_provenance = candidate_mask_provenance(card)
    provenance = {
        **base_provenance,
        'result_identity': RESULT_IDENTITY_LESION_CANDIDATE_MASK,
        'candidate_origin': cand_origin,
        'weights_sha256': cand_weights_sha,
        'task_variant': cand_task_variant,
        'source_binding': asdict(source_decision.source_binding),
        'geometry_fingerprint': series.geometry_binding['fingerprint'],
        'request_digest': req_digest,
        'dicom_rescale_digest': rescale_digest,
        'preprocess_digest': preprocess_digest,
        'postprocess_digest': postprocess_digest,
        'mask_sha256': mask_sha,
        'type_status': 'unknown',
        'type_scope': TypeOutputScope.NO_PREDICTION.value,
        'type_prediction': None,
    }
    return BoundCandidateMask(
        mask_zyx=mask_copy,
        source_binding=source_decision.source_binding,
        source_binding_dict=deepcopy(series.source_binding),
        geometry_binding=deepcopy(series.geometry_binding),
        affine_lps=affine_copy,
        model_id=expected_model_id,
        model_version=expected_version,
        weights_sha256=cand_weights_sha,
        task_variant=cand_task_variant,
        request_digest=req_digest,
        dicom_rescale_digest=rescale_digest,
        preprocess_digest=preprocess_digest,
        postprocess_digest=postprocess_digest,
        mask_sha256=mask_sha,
        result_identity=RESULT_IDENTITY_LESION_CANDIDATE_MASK,
        type_status='unknown',
        type_scope=TypeOutputScope.NO_PREDICTION.value,
        type_prediction=None,
        provenance=provenance,
        candidate_origin=cand_origin,
    )


def qualify_lesion_type_prediction(card, prediction_record, *, series=None, layer=None):
    """Strictly separate lesion_type_prediction from study_signal and candidate_mask.

    A lesion type prediction is admitted ONLY if:
    1. ``lesion_type_admission(card)`` (which includes ``product_execution_admission``) passes;
    2. ``result_identity`` is explicitly ``'lesion_type_prediction'``;
    3. It is NOT derived from ``study_signal``, ``prompt_name``, or ``segmentation_target_name``;
    4. It binds a concrete ``lesion_id``, ``result_version`` (read-only AI layer),
       ``mask_sha256``, and verified ``SourceBinding``. The supplied layer must
       carry that lesion ID, version, mask, and source binding; both layer and
       current source series are required for admission.
    """
    reference = qualify_vs_t1_source(series).source_binding if series is not None else None
    shape = getattr(getattr(series, 'volume', None), 'shape', None)
    return qualify_bound_lesion_type(card, prediction_record, layer, reference, shape)


# Only product-approved classifiers may author persisted type predictions.
PRODUCT_LESION_TYPE_CARDS = ()


def qualify_bound_lesion_type(card, prediction_record, layer, reference, source_shape):
    """Check the prediction against an independently verified source key and mask grid."""
    failed = list(lesion_type_admission(card).failed_gates)
    if prediction_record is None:
        failed.append('prediction_record')
        return AdmissionDecision(False, 'lesion-type-prediction', tuple(dict.fromkeys(failed)))

    identity = _result_value(prediction_record, 'result_identity')
    if identity != RESULT_IDENTITY_LESION_TYPE_PREDICTION:
        failed.append('result_identity')

    source_kind = _result_value(prediction_record, 'source_kind')
    if (source_kind in _PROHIBITED_TYPE_SOURCES
            or _has_result_field(prediction_record, 'study_signal')
            or _has_result_field(prediction_record, 'prompt_name')
            or _has_result_field(prediction_record, 'target_name')
            or _has_result_field(prediction_record, 'segmentation_target_name')):
        failed.append('prohibited_type_source')

    lesion_id = _result_value(prediction_record, 'lesion_id')
    if (not isinstance(lesion_id, str) or lesion_id.strip().lower() in _FALSEY_WORDS
            or layer is None or getattr(layer, 'lesion_id', None) != lesion_id):
        failed.append('lesion_id')

    result_version = _result_value(prediction_record, 'result_version')
    if not isinstance(result_version, str) or result_version.strip().lower() in _FALSEY_WORDS:
        failed.append('result_version')
    elif layer is None:
        failed.append('result_version')
    else:
        if (not getattr(layer, 'readonly', False)
                or getattr(layer, 'kind', None) != 'lesion'
                or getattr(layer, 'layer_id', None) != result_version):
            failed.append('result_version')

    mask_sha = _result_value(prediction_record, 'mask_sha256')
    if not isinstance(mask_sha, str) or not _SHA256_RE.fullmatch(mask_sha):
        failed.append('mask_sha256')
    else:
        mask = getattr(layer, 'mask', None)
        if (not isinstance(mask, np.ndarray) or mask.dtype != np.uint8 or mask.ndim != 3
                or mask.shape != source_shape or not mask.any() or _actual_mask_digest(mask) != mask_sha):
            failed.append('mask_sha256')

    binding = _coerce_source_binding(_result_value(prediction_record, 'source_binding'))
    if not _binding_complete(binding) or binding != reference:
        failed.append('source_binding')

    provenance = getattr(layer, 'provenance', None)
    layer_binding = _coerce_source_binding(provenance.get('source_binding')) if isinstance(provenance, Mapping) else None
    if not _binding_complete(layer_binding) or layer_binding != binding:
        failed.append('layer_source_binding')

    predicted_label = _result_value(prediction_record, 'type_prediction')
    if not isinstance(predicted_label, str) or predicted_label.strip().lower() in _FALSEY_WORDS:
        failed.append('type_prediction')

    return AdmissionDecision(not failed, 'lesion-type-prediction', tuple(dict.fromkeys(failed)))
