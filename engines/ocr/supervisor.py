"""Bounded, ordered OCR execution. Only the parent writes document records."""
from __future__ import annotations
import logging
from collections import deque
import multiprocessing as mp
from concurrent.futures import CancelledError, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from engines.ocr.page_worker import (
    initialize_worker, read_cached_page, read_pass_task, read_serial_task, recognize_task, settings_snapshot,
)
from engines.ocr.recognition import full_page_passes

logger = logging.getLogger(__name__)

@dataclass
class Ticket:
    args: tuple
    future: object = None
    ready: object = None
    pool: object = None
    passes: list | None = None

class OCRSupervisor:
    def __init__(self, workers, *, mode="process", heartbeat=None):
        if mode not in {"process", "sequential"}:
            raise ValueError("OCR_EXECUTION_MODE must be process or sequential")
        self.workers = max(1, int(workers))
        self.mode = mode
        self.heartbeat = heartbeat
        self.pool = None
        self.use_library = True
        self.fallback_reason = ""
        self.process_results = self.sequential_results = self.parent_cache_results = 0
        self.peak_pending = 0
        self.pending = 0
        # Set when fewer pages than workers need the full recognition: the
        # readings of one page are then shared between the idle workers.
        self.share_pages = False
        self._shared = []

    @property
    def max_pending(self):
        return 2 * self.workers if self.pool is not None else 1

    def __enter__(self):
        if self.mode == "process" and self.workers > 1:
            if mp.current_process().daemon:
                self.fallback_reason = "daemon_process"
            else:
                self._start()
        return self

    def _start(self):
        try:
            self.pool = ProcessPoolExecutor(max_workers=self.workers,
                mp_context=mp.get_context("spawn"), initializer=initialize_worker,
                initargs=(settings_snapshot(), self.use_library))
        except (OSError, RuntimeError) as exc:
            self._fallback(exc)

    def _recover(self, exc):
        """After a lost worker, restart once with tesseract.exe before going sequential."""
        if not self.use_library:
            self._fallback(exc)
            return
        logger.warning("OCR worker lost; restarting the pool with tesseract.exe: %s", exc)
        self.fallback_reason = f"{type(exc).__name__}:restarted"
        self.use_library = False
        self._close()
        self._start()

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
        ticket = Ticket(args, future, ready)
        if ready is None:
            if self.share_pages and self.pool is not None and not (len(args) > 3 and args[3]):
                self._share(ticket)
            else:
                self._send(ticket, recognize_task, args)
        self.pending += 1
        self.peak_pending = max(self.peak_pending, self.pending)
        return ticket

    def _share(self, ticket):
        ticket.passes = []
        # The slowest readings first, so that none is left alone at the end.
        for key in sorted(full_page_passes(), reverse=True):
            part = Ticket((*ticket.args[:2], *key))
            self._send(part, read_pass_task, part.args)
            ticket.passes.append((key, part))
        self._shared.append(ticket)

    def _finish_shared(self):
        """Gather the shared readings, then let the usual recognition judge them."""
        shared, self._shared = self._shared, []
        for ticket in shared:
            ready = {}
            for key, part in ticket.passes:
                try:
                    value, received = self._collect(part, read_pass_task, part.args)
                except Exception as exc:
                    # The recognition makes a missing reading itself.
                    logger.warning("Shared OCR reading failed; it will be repeated: %s", exc)
                    continue
                if received:
                    ready[key] = value
            path, page_index, source_hash = ticket.args[:3]
            ticket.args = (path, page_index, source_hash, False, ready)
            self._send(ticket, recognize_task, ticket.args)

    def _send(self, ticket, task, args):
        """Hand the work to the pool; without one the ticket stays unsent."""
        ticket.future = None
        while self.pool is not None:
            ticket.pool = self.pool
            try:
                ticket.future = self.pool.submit(task, *args)
                return
            except (BrokenProcessPool, OSError) as exc:
                self._recover(exc)

    def _collect(self, ticket, task, args):
        """Return (value, True) from the pool, or (None, False) if it is gone."""
        while ticket.future is not None:
            # wait() distinguishes a polling timeout from a task's own TimeoutError.
            while not wait([ticket.future], timeout=10).done:
                if self.heartbeat is not None:
                    self.heartbeat()
            try:
                return ticket.future.result(), True
            except (BrokenProcessPool, CancelledError) as exc:
                if ticket.pool is self.pool:
                    self._recover(exc)
                self._send(ticket, task, args)
        return None, False

    def read_serials(self, source_path, page_indexes):
        """Yield (page_index, FastRead) in order for the given first pages."""
        remaining = iter(page_indexes)
        waiting = deque()
        try:
            while True:
                while len(waiting) < self.max_pending and (index := next(remaining, None)) is not None:
                    ticket = Ticket((source_path, index))
                    self._send(ticket, read_serial_task, ticket.args)
                    waiting.append(ticket)
                if not waiting:
                    return
                ticket = waiting.popleft()
                value, received = self._collect(ticket, read_serial_task, ticket.args)
                yield ticket.args[1], value if received else read_serial_task(*ticket.args)
        finally:
            for ticket in waiting:
                if ticket.future is not None:
                    ticket.future.cancel()

    def result(self, ticket):
        try:
            if ticket.ready is not None:
                self.parent_cache_results += 1
                return ticket.ready
            if ticket.passes is not None:
                self._finish_shared()
            value, received = self._collect(ticket, recognize_task, ticket.args)
            if received:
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
