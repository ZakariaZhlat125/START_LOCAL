"""Bounded, ordered OCR execution. Only the parent writes document records."""
from __future__ import annotations
import logging
import multiprocessing as mp
from concurrent.futures import ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from engines.ocr.page_worker import initialize_worker, recognize_task, settings_snapshot, read_cached_page

logger = logging.getLogger(__name__)

@dataclass
class Ticket:
    args: tuple
    future: object = None
    ready: object = None

class OCRSupervisor:
    def __init__(self, workers, *, mode="process", heartbeat=None):
        if mode not in {"process", "sequential"}:
            raise ValueError("OCR_EXECUTION_MODE must be process or sequential")
        self.workers = max(1, int(workers))
        self.mode = mode
        self.heartbeat = heartbeat
        self.pool = None
        self.fallback_reason = ""
        self.process_results = self.sequential_results = self.parent_cache_results = 0
        self.peak_pending = 0
        self.pending = 0

    @property
    def max_pending(self):
        return 2 * self.workers if self.pool is not None else 1

    def __enter__(self):
        if self.mode == "process" and self.workers > 1:
            if mp.current_process().daemon:
                self.fallback_reason = "daemon_process"
            else:
                try:
                    self.pool = ProcessPoolExecutor(max_workers=self.workers,
                        mp_context=mp.get_context("spawn"), initializer=initialize_worker,
                        initargs=(settings_snapshot(),))
                except (OSError, RuntimeError) as exc:
                    self._fallback(exc)
        return self

    def _fallback(self, exc):
        self.fallback_reason = type(exc).__name__
        logger.warning("OCR pool unavailable; switching to safe sequential OCR: %s", exc)
        self._close()

    def _close(self):
        pool, self.pool = self.pool, None
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)

    def submit(self, *args):
        if self.pending >= self.max_pending:
            raise RuntimeError("OCR pending limit exceeded")
        future = None
        ready = None
        if self.pool is not None:
            ready = read_cached_page(args[2], args[1])
        if self.pool is not None and ready is None:
            try:
                future = self.pool.submit(recognize_task, *args)
            except (BrokenProcessPool, OSError) as exc:
                self._fallback(exc)
        self.pending += 1
        self.peak_pending = max(self.peak_pending, self.pending)
        return Ticket(args, future, ready)

    def result(self, ticket):
        try:
            if ticket.ready is not None:
                self.parent_cache_results += 1
                return ticket.ready
            if self.pool is not None and ticket.future is not None:
                # wait() distinguishes a polling timeout from a task's own TimeoutError.
                while not wait([ticket.future], timeout=10).done:
                    if self.heartbeat is not None:
                        self.heartbeat()
                try:
                    value = ticket.future.result()
                except BrokenProcessPool as exc:
                    self._fallback(exc)
                else:
                    self.process_results += 1
                    return value
            value = recognize_task(*ticket.args)
            self.sequential_results += 1
            return value
        finally:
            self.pending -= 1

    def metrics(self):
        backend = "mixed" if self.process_results and self.sequential_results else ("process" if self.process_results else ("cache" if self.parent_cache_results and not self.sequential_results else "sequential"))
        return {"ocr_execution_backend": backend, "ocr_document_workers": self.workers if self.process_results else 1,
                "ocr_configured_workers": self.workers, "ocr_process_results": self.process_results,
                "ocr_sequential_results": self.sequential_results, "ocr_parent_cache_results": self.parent_cache_results, "ocr_peak_pending": self.peak_pending,
                "ocr_fallback_reason": self.fallback_reason}

    def __exit__(self, exc_type, exc, tb):
        self._close()
        return False
