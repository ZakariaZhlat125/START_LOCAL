"""Cooperative cancellation. No process killing or source-file deletion."""
from datetime import timedelta
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from apps.ingestion.models import ProcessingJob, Upload
from apps.audit.models import AuditEvent
from .task_state import STALE_SECONDS
import logging
logger = logging.getLogger(__name__)
MARKER = 'TASK4B1_CANCEL_REQUESTED'
CANCELLED_STAGES = ('cancelled_pending', 'cancelled_running')

class TaskCancelled(BaseException):
    """Deliberately bypasses generic Exception-based OCR fallback handlers."""


def lifecycle(status, stage, last_error):
    if status == 'failed' and stage in CANCELLED_STAGES:
        return 'cancelled'
    if status == 'running' and last_error == MARKER:
        return 'cancelling'
    return status


def checkpoint(job):
    row = ProcessingJob.objects.filter(pk=job.pk).values('status', 'task_id', 'last_error').first()
    # A row that is no longer this attempt's was released while it was silent.
    if (row is None or row['status'] != 'running' or row['task_id'] != job.task_id
            or row['last_error'] == MARKER):
        raise TaskCancelled()


def finish_abandoned(now=None):
    """Finish requested cancellations whose worker stopped before seeing them."""
    limit = (now or timezone.now()) - timedelta(seconds=STALE_SECONDS)
    count = 0
    for job in ProcessingJob.objects.filter(Q(heartbeat_at__lt=limit) | Q(heartbeat_at=None),
                                            status='running', last_error=MARKER):
        count += finish_cancelled(job)['status'] == 'cancelled'
    return count


def request_running(actor, upload_id):
    # Caller holds queue lock. A running row stays occupied until cleanup finishes.
    job = ProcessingJob.objects.select_for_update(of=('self',)).filter(upload_id=upload_id, upload__owner=actor, upload__deleted_at__isnull=True).first()
    if job is None:
        raise PermissionError('Job not available')
    if job.status != 'running':
        raise ValueError('Job no longer running')
    if job.last_error != MARKER:
        job.last_error = MARKER
        job.save(update_fields=['last_error', 'updated_at'])
        AuditEvent.objects.create(actor=actor, action='task4.cancel_requested', entity_type='Upload', entity_id=str(upload_id), metadata={'task_id':job.task_id,'attempt':job.attempt_count})


def finish_cancelled(job):
    # Only generated output belonging to this upload is removed. Source and cache stay intact.
    with transaction.atomic():
        upload = Upload.objects.select_for_update().get(pk=job.upload_id)
        current = ProcessingJob.objects.select_for_update().get(pk=job.pk)
        if current.status != 'running' or current.task_id != job.task_id or current.last_error != MARKER:
            # Already released or taken over: its rows and files are not ours.
            return {'upload_id': job.upload_id, 'status': 'superseded'}
        outputs = []
        for doc in upload.documents.all():
            name = doc.output_file.name
            expected = f'uploads/{upload.public_id}/documents/{doc.public_id}.pdf'
            if name == expected:
                outputs.append((doc.output_file.storage, name))
        count = upload.documents.count()
        upload.documents.all().delete()
        now = timezone.now()
        upload.status = 'failed'
        upload.document_count = 0
        upload.error_message = 'Cancelled by user'
        upload.finished_at = now
        upload.save(update_fields=['status','document_count','error_message','finished_at'])
        current.status = 'failed'
        current.stage = 'cancelled_running'
        current.last_error = 'Cancelled by user'
        current.finished_at = current.heartbeat_at = now
        priority = (current.phase_metrics or {}).get('_queue_priority', 'normal')
        current.phase_metrics = {'_queue_priority':priority, 'cancelled':True, 'discarded_documents':count}
        current.save(update_fields=['status','stage','last_error','finished_at','heartbeat_at','phase_metrics','updated_at'])
        AuditEvent.objects.create(action='task4.cancelled_running', entity_type='Upload', entity_id=str(upload.pk), metadata={'task_id':current.task_id,'attempt':current.attempt_count,'discarded_documents':count})
    # After DB commit, old UUID paths cannot overlap a retry. Never delete unknown paths.
    for storage, name in outputs:
        try:
            storage.delete(name)
        except Exception:
            logger.exception('CANCEL_OUTPUT_CLEANUP_FAILED path=%s', name)
    return {'upload_id':job.upload_id,'status':'cancelled','discarded_documents':count}
