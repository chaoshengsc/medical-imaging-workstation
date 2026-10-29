"""Source-bound candidate worker and isolated subprocess supervision."""

import os
import shutil
import tempfile
from copy import deepcopy
from threading import Event

from PySide6.QtCore import QThread

from tumor_model_admission import (
    CandidateAdmissionError,
    candidate_mask_admission,
    qualify_bound_candidate_mask,
)
from vs_seg_t1_adapter import prepare_vs_t1_image
from vs_seg_t1_worker import (
    attested_candidate_record,
    save_bound_candidate_npz,
    stage_vs_t1_worker_job,
    verify_worker_candidate,
)


class CandidateMaskWorker(QThread):
    """在后台线程驱动受监督的独立子进程候选推理，并校验来源/几何/预处理/模型绑定。"""

    def __init__(self, card, request, source, document_id, series_uid,
                 source_binding, geometry_binding, generation, *,
                 supervisor=None, job_dir=None, artifact_output_path=None, parent=None):
        super().__init__(parent)
        self.card = card
        self.request = request
        self.source = source
        self.document_id = document_id
        self.series_uid = series_uid
        self.source_binding = deepcopy(source_binding)
        self.geometry_binding = deepcopy(geometry_binding)
        self.generation = int(generation)
        self._supervisor = supervisor
        self._owns_supervisor = supervisor is None
        self._job_dir = os.path.abspath(os.fspath(job_dir)) if job_dir is not None else None
        self._owns_job_dir = job_dir is None
        self.artifact_output_path = (
            os.path.abspath(os.fspath(artifact_output_path))
            if artifact_output_path is not None else None
        )
        self.cancelled = Event()
        self.bound_candidate = None
        self.artifact_path = None
        self.error = None
        self.failed_gates = ()
        self.termination_reason = None
        self._handle = None

    def cancel(self):
        """只取消本任务自己的 handle；共享监督器上的其他任务不受影响。"""
        self.cancelled.set()
        handle = self._handle
        if handle is not None:
            try:
                handle.cancel()
            except Exception:
                pass

    def run(self):
        work_dir = self._job_dir
        temp_root = None
        sup = self._supervisor
        try:
            if self.cancelled.is_set():
                self.termination_reason = 'cancelled_by_ui'
                return
            decision = candidate_mask_admission(self.card)
            if not decision.admitted:
                raise CandidateAdmissionError(decision.failed_gates)
            prepared = prepare_vs_t1_image(self.request, self.source)
            if self.cancelled.is_set():
                self.termination_reason = 'cancelled_by_ui'
                return
            if work_dir is None:
                temp_root = tempfile.mkdtemp(prefix='mui-vs-worker-')
                work_dir = os.path.join(temp_root, 'job')
            else:
                os.makedirs(os.path.dirname(work_dir), exist_ok=True)
            staged_job = stage_vs_t1_worker_job(prepared, work_dir)
            if self.cancelled.is_set():
                self.termination_reason = 'cancelled_by_ui'
                return
            if sup is None:
                raise ValueError('An explicit VSWorkerSupervisor is required for candidate execution')
            handle = sup.start(
                staged_job,
                case_token=f'{self.document_id}:{self.series_uid}:{self.generation}',
            )
            self._handle = handle
            if self.cancelled.is_set():
                handle.cancel()
            outcome = handle.wait()
            self.termination_reason = outcome.status
            if self.cancelled.is_set() or outcome.status != 'succeeded':
                self.error = (
                    outcome.failure_code
                    or f'Candidate worker ended in status {outcome.status} (exit={outcome.exit_code})'
                )
                return
            verified = verify_worker_candidate(staged_job, prepared, self.source)
            bound = qualify_bound_candidate_mask(
                self.card,
                attested_candidate_record(staged_job, verified),
                self.source,
                request=self.request,
                prepared=prepared,
            )
            if self.cancelled.is_set():
                self.termination_reason = 'cancelled_by_ui'
                return
            if self.artifact_output_path is not None:
                self.artifact_path = save_bound_candidate_npz(self.artifact_output_path, bound)
            self.bound_candidate = bound
        except CandidateAdmissionError as exc:
            self.failed_gates = exc.failed_gates
            self.error = str(exc)
        except Exception as exc:
            self.error = str(exc)
        finally:
            if self._owns_supervisor and sup is not None:
                try:
                    sup.shutdown(wait=True)
                except Exception:
                    pass
            if temp_root and os.path.isdir(temp_root):
                shutil.rmtree(temp_root, ignore_errors=True)
