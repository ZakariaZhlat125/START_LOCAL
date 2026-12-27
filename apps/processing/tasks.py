import logging
import threading
from celery import shared_task
from celery.signals import worker_ready, worker_shutdown

logger = logging.getLogger(__name__)
_stop = threading.Event()
_thread = None


def _dispatch_loop(app):
    from django.db import close_old_connections, connections
    from .cancellation import finish_abandoned
    from .queue_manager import dispatch_next
    from .queue_policy import POLL_SECONDS
    app.set_current()
    publisher = app.tasks["smartarchive.process_upload"].apply_async
    try:
        while not _stop.is_set():
            try:
                close_old_connections()
                finish_abandoned()
                dispatch_next(publisher)
            except Exception:
                logger.exception('TASK4B_DISPATCH_LOOP_ERROR')
            if _stop.wait(POLL_SECONDS):
                break
    finally:
        connections.close_all()


@worker_ready.connect(weak=False)
def start_queue_dispatcher(sender=None, **kwargs):
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    if sender is None or getattr(sender, "app", None) is None:
        logger.error("TASK4B_NO_WORKER_APP")
        return
    _stop.clear()
    _thread = threading.Thread(target=_dispatch_loop, args=(sender.app,), name='task4b-queue', daemon=True)
    _thread.start()
    logger.info('TASK4B_DISPATCHER_STARTED')


@worker_shutdown.connect(weak=False)
def stop_queue_dispatcher(**kwargs):
    _stop.set()
    if _thread is not None:
        _thread.join(timeout=2)


@shared_task(bind=True, name='smartarchive.process_upload', acks_late=True)
def process_upload_task(self, upload_id: int) -> dict:
    from engines.pdf.pipeline import process_upload
    from apps.processing.task_manager import execute_delivery
    return execute_delivery(upload_id, self.request.id or '', process_upload)
