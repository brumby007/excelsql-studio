"""Progress reporting & cooperative cancellation for long-running core operations.

Core code (loader / engine / exporter / compare) never touches Qt: it only receives a
``Progress`` object and calls :meth:`Progress.report` with a fraction in ``0..1`` (or
``None`` for an indeterminate busy phase) and a short human readable step text, and
:meth:`Progress.check` at safe cancellation points.

The UI supplies an implementation that forwards reports to a progress dialog running in
the main thread; plain callers/tests can omit the argument entirely (``NULL_PROGRESS``).
"""
from __future__ import annotations


class OperationCancelled(Exception):
    """Raised at a safe checkpoint when the user asked to cancel the running operation."""


class Progress:
    """No-op progress sink; subclass or use :meth:`slice` to map sub-task progress."""

    def report(self, frac: float | None, text: str = "") -> None:  # noqa: D401 - trivial
        pass

    def check(self) -> None:
        """Raise :class:`OperationCancelled` if cancellation was requested."""
        return None

    @property
    def cancelled(self) -> bool:
        return False

    def slice(self, lo: float, hi: float, prefix: str = "") -> "SlicedProgress":
        """Return a child progress mapping its 0..1 range into ``[lo, hi]`` of this one."""
        return SlicedProgress(self, lo, hi, prefix)


class SlicedProgress(Progress):
    """Maps a child task's 0..1 progress onto a sub-range of its parent."""

    def __init__(self, parent: Progress, lo: float, hi: float, prefix: str = "") -> None:
        self._parent = parent
        self._lo = float(lo)
        self._hi = float(hi)
        self._prefix = prefix

    def report(self, frac: float | None, text: str = "") -> None:
        msg = f"{self._prefix}{text}" if self._prefix else text
        if frac is None:
            self._parent.report(None, msg)
            return
        f = max(0.0, min(1.0, float(frac)))
        self._parent.report(self._lo + (self._hi - self._lo) * f, msg)

    def check(self) -> None:
        self._parent.check()

    @property
    def cancelled(self) -> bool:
        return self._parent.cancelled


NULL_PROGRESS = Progress()


def as_progress(progress: Progress | None) -> Progress:
    """Normalise ``None`` to the shared no-op progress sink."""
    return progress if progress is not None else NULL_PROGRESS
