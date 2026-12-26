"""Database-backed dispatch identity, lifecycle journal and independent heartbeat.
Celery remains transport. Never automatically replay or reset running jobs.
"""
import logging
import threading
import uuid
from contextlib import contextmanager

from django.db import close_old_connections, connections, transaction
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.ingestion.models import ProcessingJob, Upload
from .task_state import HEARTBEAT_SECONDS, delivery_allowed

logger = logging.getLogger(__name__)


def journal(upload_id, event, **metadata):
    # Observability is best-effort: it must not change a successful OCR outcome.
    try:
        with transaction.atomic():
            AuditEvent.objects.create(action='task4.' + event, entity_type='Upload',
                                      entity_id=str(upload_id), metadata=metadata)
    except Exception:
        logger.exception('TASK_JOURNAL_FAILED upload=%s event=%s', upload_id, event)


def dispatch_uploads(upload_ids):
    # The committed ProcessingJob rows ARE the queue. No broker publishing in HTTP.
    for upload_id in upload_ids:
        journal(upload_id, 'queued')


@contextmanager
def worker_heartbeat(upload_id, token):
    """Separate thread/DB connection: heartbeat does not fake progress.
    It may report a live process with a stalled OCR call; not proof of progress.
    """
    stop = threading.Event()
    def beat():
        try:
            while not stop.wait(HEARTBEAT_SECONDS):
                try:
                    close_old_connections()
                    ProcessingJob.objects.filter(upload_id=upload_id, status='running', task_id=token).update(
                        heartbeat_at=timezone.now())
                except Exception:
                    logger.exception('TASK_HEARTBEAT_FAILED upload=%s', upload_id)
        finally:
            connections.close_all()
    thread = threading.Thread(target=beat, name='task4-heartbeat', daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=2)


def execute_delivery(upload_id, token, processor):
    row = ProcessingJob.objects.filter(upload_id=upload_id).values('status', 'task_id').first()
    if not row or not delivery_allowed(row['status'], row['task_id'], token):
        logger.info('TASK_DELIVERY_IGNORED upload=%s', upload_id)
        return {'upload_id': upload_id, 'status': 'delivery_ignored'}
    # The atomic row claim inside process_upload is authoritative; this check
    # only avoids spawning a thread for obvious stale deliveries.
    with worker_heartbeat(upload_id, token):
        return processor(upload_id=upload_id, celery_task_id=token)
