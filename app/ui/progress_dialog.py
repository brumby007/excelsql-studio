"""Modal progress dialog and background task runner for long-running UI operations.

The actual work runs in a :class:`QThread` so the dialog stays responsive: the step
text / percentage / elapsed time keep updating and the「取消」button can interrupt
blocking phases (e.g. a DuckDB query via ``engine.interrupt``).

Short operations (finishing within ``grace_ms``) never show the dialog at all, so
small imports do not flash a window.

Usage::

    res = run_task(self, "正在导入 Excel → 写入 DuckDB", work_fn, on_cancel=...)
    if res.cancelled: ...
    elif res.error: ...
    else: use res.value

``work_fn(progress)`` runs in the worker thread and calls ``progress.report(frac, text)``
(``frac`` in 0..1, or ``None`` for an indeterminate busy phase) and ``progress.check()``.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from PySide6.QtCore import QEventLoop, QThread, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.progress import NULL_PROGRESS, OperationCancelled, Progress


@dataclass
class TaskResult:
    ok: bool
    value: Any = None
    error: BaseException | None = None
    cancelled: bool = False


class ProgressDialog(QDialog):
    """Modal window showing the current step, a progress bar, percentage and elapsed time."""

    progressReported = Signal(object, str)   # (float | None, text) - safe to emit from any thread

    def __init__(
        self,
        title: str,
        parent: QWidget | None = None,
        cancellable: bool = True,
        on_cancel: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setWindowModality(Qt.ApplicationModal)
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self.setFixedWidth(480)
        self._cancellable = cancellable
        self._on_cancel = on_cancel
        self._cancelled = False
        self._done = False
        self._t0 = time.perf_counter()

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(10)

        self.title_label = QLabel(title, self)
        self.title_label.setStyleSheet("font-weight: bold; font-size: 13px;")
        self.title_label.setWordWrap(True)
        root.addWidget(self.title_label)

        self.step_label = QLabel("准备中…", self)
        self.step_label.setWordWrap(True)
        self.step_label.setMinimumHeight(36)
        self.step_label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        root.addWidget(self.step_label)

        self.bar = QProgressBar(self)
        self.bar.setRange(0, 1000)
        self.bar.setValue(0)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(16)
        root.addWidget(self.bar)

        info = QHBoxLayout()
        self.percent_label = QLabel("0%", self)
        self.elapsed_label = QLabel("已耗时 0.0 秒", self)
        self.elapsed_label.setStyleSheet("color: palette(mid);")
        info.addWidget(self.percent_label)
        info.addStretch(1)
        info.addWidget(self.elapsed_label)
        root.addLayout(info)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = QPushButton("取消", self)
        self.btn_cancel.setAutoDefault(False)
        self.btn_cancel.setDefault(False)
        self.btn_cancel.setVisible(cancellable)
        self.btn_cancel.clicked.connect(self.request_cancel)
        btn_row.addWidget(self.btn_cancel)
        root.addLayout(btn_row)

        self.progressReported.connect(self._apply_progress)
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._tick)

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._t0 = time.perf_counter()
        self._timer.start()

    def on_worker_finished(self) -> None:
        """Called in the main thread when the background task has ended."""
        self._done = True
        self._timer.stop()
        self.accept()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
        if not self._done:
            # Closing with the window X button is treated as a cancel request, not as
            # dismissing the dialog while the work keeps running.
            if self._cancellable:
                self.request_cancel()
            event.ignore()
            return
        super().closeEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.key() == Qt.Key_Escape:
            if self._cancellable:
                self.request_cancel()
            event.accept()
            return
        super().keyPressEvent(event)

    def reject(self) -> None:
        # Esc / programmatic reject must never dismiss the dialog while work is running.
        if self._done:
            super().reject()
        elif self._cancellable:
            self.request_cancel()

    # ------------------------------------------------------------------ progress slots
    def _apply_progress(self, frac: object, text: str) -> None:
        if frac is None:
            if self.bar.maximum() != 0:
                self.bar.setRange(0, 0)
            if not self._cancelled:
                self.percent_label.setText("处理中…")
        else:
            f = max(0.0, min(1.0, float(frac)))
            if self.bar.maximum() == 0:
                self.bar.setRange(0, 1000)
            self.bar.setValue(int(round(f * 1000)))
            if not self._cancelled:
                self.percent_label.setText(f"{int(round(f * 100))}%")
        if text and not self._cancelled:
            self.step_label.setText(text)
        self._tick()

    def _tick(self) -> None:
        self.elapsed_label.setText(f"已耗时 {time.perf_counter() - self._t0:.1f} 秒")

    # ------------------------------------------------------------------ cancel
    def request_cancel(self) -> None:
        if not self._cancellable or self._cancelled or self._done:
            return
        self._cancelled = True
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.setText("正在取消…")
        self.step_label.setText("正在取消，请稍候…")
        self.percent_label.setText("取消中")
        cb = self._on_cancel
        if cb is not None:
            try:
                cb()
            except Exception:  # noqa: BLE001 - cancellation hook must never crash the UI
                pass

    @property
    def cancelled(self) -> bool:
        return self._cancelled


class _WorkerProgress(Progress):
    """Progress implementation handed to the worker thread."""

    def __init__(self, dialog: ProgressDialog, cancel_event: threading.Event) -> None:
        self._dialog = dialog
        self._event = cancel_event

    def report(self, frac: float | None, text: str = "") -> None:
        self._dialog.progressReported.emit(frac, text)

    def check(self) -> None:
        if self._event.is_set():
            raise OperationCancelled()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()


class _TaskWorker(QThread):
    def __init__(self, fn: Callable[[Progress], Any], progress: Progress) -> None:
        super().__init__()
        self.fn = fn
        self.progress = progress
        self.value: Any = None
        self.error: BaseException | None = None
        self.cancelled = False

    def run(self) -> None:  # noqa: D401 - QThread override
        try:
            self.value = self.fn(self.progress)
        except OperationCancelled:
            self.cancelled = True
        except BaseException as exc:  # noqa: BLE001 - delivered to the main thread
            self.error = exc


def run_task(
    parent: QWidget | None,
    title: str,
    fn: Callable[[Progress], Any],
    *,
    cancellable: bool = True,
    on_cancel: Callable[[], None] | None = None,
    grace_ms: int = 120,
) -> TaskResult:
    """Run ``fn(progress)`` in a background thread behind a modal progress dialog.

    Blocks (via a nested Qt event loop) until the task finishes or is cancelled, then
    returns a :class:`TaskResult`.  Operations that finish within ``grace_ms`` never show
    the dialog.  Exceptions raised by ``fn`` are returned in ``TaskResult.error``; if
    cancellation was requested and the task failed because of it (e.g. an interrupted
    DuckDB query), the result is reported as ``cancelled`` instead of an error.
    """
    app = QApplication.instance()
    if app is None:
        try:
            return TaskResult(True, value=fn(NULL_PROGRESS))
        except OperationCancelled:
            return TaskResult(False, cancelled=True)
        except BaseException as exc:  # noqa: BLE001
            return TaskResult(False, error=exc)

    cancel_event = threading.Event()

    def _cancel_hook() -> None:
        cancel_event.set()
        if on_cancel is not None:
            on_cancel()

    dlg = ProgressDialog(title, parent, cancellable=cancellable, on_cancel=_cancel_hook)
    prog = _WorkerProgress(dlg, cancel_event)
    worker = _TaskWorker(fn, prog)
    worker.finished.connect(dlg.on_worker_finished)
    dlg.start()
    worker.start()

    if grace_ms > 0:
        deadline = time.perf_counter() + grace_ms / 1000.0
        while not worker.isFinished() and time.perf_counter() < deadline:
            app.processEvents(QEventLoop.ExcludeUserInputEvents, 10)
            worker.wait(5)

    if not worker.isFinished():
        dlg.show()
        if not dlg._done:
            dlg.exec()
    worker.wait()
    dlg.hide()
    dlg.deleteLater()

    # A cancel request always wins: even if the worker fn did not notice the flag and
    # returned a value (e.g. a query that could not be interrupted), the caller must not
    # treat the result as a success.
    if worker.cancelled or cancel_event.is_set():
        return TaskResult(False, cancelled=True)
    if worker.error is not None:
        return TaskResult(False, error=worker.error)
    return TaskResult(True, value=worker.value)
