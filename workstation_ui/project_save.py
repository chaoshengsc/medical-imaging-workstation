"""Single-worker project save lifecycle, separate from main-window controls."""

import os

from PySide6.QtCore import QEventLoop, QObject, QThread, QTimer


class ProjectSaveWorker(QThread):
    """Write one immutable snapshot and report its receipt on the GUI thread."""

    def __init__(self, snapshot, path, generation, writer, parent=None):
        super().__init__(parent)
        self.snapshot, self.path, self.generation = snapshot, path, generation
        self.writer = writer
        self.receipt, self.error = None, None

    def run(self):
        try:
            self.receipt = self.writer(self.snapshot, self.path)
        except Exception as exc:
            self.error = str(exc)


class ProjectSaveCoordinator(QObject):
    """Own one document's timers, worker, generation and coalesced save state.

    capture_latest returns a frozen snapshot and destination only when a save starts.
    on_saved handles the host's recent-session UI state after a current receipt.
    """

    def __init__(self, *, capture_latest, writer, status_changed, on_saved, parent=None):
        super().__init__(parent)
        self.capture_latest = capture_latest
        self.writer = writer
        self.status_changed = status_changed
        self.on_saved = on_saved
        self.document = None
        self.worker = None
        self.pending = False
        self.generation = 0
        self.sync_wait = False
        self.last_error = ''
        self.last_saved_at = ''
        self.idle = QTimer(self); self.idle.setSingleShot(True); self.idle.setInterval(2000)
        self.maximum = QTimer(self); self.maximum.setSingleShot(True); self.maximum.setInterval(30000)
        self.idle.timeout.connect(self.start)
        self.maximum.timeout.connect(self.start)

    def bind(self, document):
        if self.document is not document:
            self.generation += 1
            self.idle.stop(); self.maximum.stop()
        self.document = document
        self.last_error = ''
        self.last_saved_at = document.saved_at

    def document_changed(self, document, *, autosave_enabled, leaving_document):
        if document is not self.document:
            return
        self.status_changed()
        if (not autosave_enabled or leaving_document
                or document.revision == document.saved_revision
                or not document.study_uid or not any(r.source_binding for r in document.series.values())):
            return
        self.idle.start()
        if not self.maximum.isActive():
            self.maximum.start()

    def invalidate_path(self):
        self.generation += 1
        self.pending = self.worker is not None

    def start(self):
        self.idle.stop(); self.maximum.stop()
        if self.document is None:
            return False
        if self.worker is not None:
            self.pending = True
            return True
        try:
            snapshot, path = self.capture_latest()
            worker = ProjectSaveWorker(snapshot, path, self.generation, self.writer, self)
            self.worker = worker; self.pending = False
            self.last_error = ''
            worker.finished.connect(self.finished)
            worker.start()
            self.status_changed()
            return True
        except (OSError, ValueError, TypeError, AttributeError, MemoryError) as exc:
            self.last_error = str(exc); self.pending = False
            self.status_changed()
            return False

    def finished(self, worker=None):
        worker = worker if worker is not None else self.sender()
        if worker is not self.worker:
            return
        self.worker = None
        doc = self.document
        manifest = worker.snapshot.manifest
        current = (doc is not None and worker.generation == self.generation
                   and manifest['document_id'] == doc.document_id)
        pending = self.pending; self.pending = False
        completion_error = False
        if current:
            if worker.error is not None:
                self.last_error = worker.error
                completion_error = True
            elif worker.receipt is not None:
                receipt = worker.receipt
                expected_path = doc.project_path or worker.path
                valid = (receipt.document_id == doc.document_id
                         and receipt.revision == manifest['revision']
                         and os.path.abspath(receipt.path) == os.path.abspath(worker.path)
                         == os.path.abspath(expected_path))
                if valid:
                    doc.project_path = receipt.path
                    doc.saved_revision = receipt.revision
                    doc.saved_at = receipt.saved_at
                    self.last_saved_at = receipt.saved_at; self.last_error = ''
                    if doc.revision == receipt.revision:
                        self.idle.stop(); self.maximum.stop()
                        self.on_saved(doc)
                else:
                    self.last_error = 'Project save receipt does not match the document, revision or path'
                    completion_error = True
            else:
                self.last_error = 'Project save returned no receipt'
                completion_error = True
        self.status_changed()
        worker.deleteLater()
        if pending and doc is not None and (not current or not completion_error) and not self.sync_wait:
            self.start()

    def wait_worker(self):
        worker = self.worker
        if worker is not None:
            loop = QEventLoop(self)
            worker.finished.connect(loop.quit)
            loop.exec()
