"""Persistent DB queue. One live reservation or running job across all workers.
A lost publish is never retried automatically. Explicit recovery rotates its token.
"""
import logging
import uuid
from contextlib import contextmanager

from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from apps.audit.models import AuditEvent
from apps.ingestion.models import ProcessingJob, Upload
from .queue_policy import priority, queue_key, reservation_recoverable, PRIORITIES

logger = logging.getLogger(__name__)
LOCK_KEY = 48120616402


@contextmanager
def queue_lock():
    if connection.vendor != 'postgresql':
        raise RuntimeError('Phase 4B requires PostgreSQL advisory locks')
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [LOCK_KEY])
        yield


def paused():
    state = AuditEvent.objects.filter(entity_type='TaskQueue', entity_id='global',
        action__in=('task4.queue_paused', 'task4.queue_resumed')).order_by('-pk').values_list('action', flat=True).first()
    return state == 'task4.queue_paused'


def pending_jobs():
    qs = ProcessingJob.objects.filter(status='queued', task_id='', upload__status='queued')
    if any(f.name == 'deleted_at' for f in Upload._meta.fields):
        qs = qs.filter(upload__deleted_at__isnull=True)
    return qs


def occupied_jobs():
    return ProcessingJob.objects.filter(Q(status='running') | (Q(status='queued') & ~Q(task_id='')))


def event(upload_id, action, actor=None, **metadata):
    # Queue control and its audit record commit together, unlike best-effort progress logs.
    AuditEvent.objects.create(actor=actor, action='task4.' + action,
        entity_type='Upload' if upload_id is not None else 'TaskQueue',
        entity_id=str(upload_id) if upload_id is not None else 'global', metadata=metadata)


def reserve_next():
    with queue_lock():
        if paused() or occupied_jobs().exists():
            return None
        rows = sorted(pending_jobs().only('pk', 'upload_id', 'phase_metrics'), key=queue_key)
        for candidate in rows:
            # A concurrently deleted/retried row may no longer qualify.
            job = pending_jobs().select_for_update(of=('self',)).filter(pk=candidate.pk).first()
            if job is None:
                continue
            token = uuid.uuid4().hex
            job.task_id = token
            job.stage = 'queued'
            job.save(update_fields=['task_id', 'stage', 'updated_at'])
            event(job.upload_id, 'dispatch_reserved', task_id=token, priority=priority(job.phase_metrics))
            return job.upload_id, token
    return None


def dispatch_next(publisher=None):
    # Never publish from an enclosing uncommitted transaction.
    if connection.in_atomic_block:
        raise RuntimeError('dispatch_next requires autocommit')
    reservation = reserve_next()
    if reservation is None:
        return False
    upload_id, token = reservation
    if publisher is None:
        from .tasks import process_upload_task
        publisher = process_upload_task.apply_async
    from .task_manager import journal
    try:
        publisher(args=(upload_id,), task_id=token, retry=False)
    except Exception as exc:
        # Publish may have succeeded despite an exception. Keep reservation;
        # staff can fence the old token only while the row is still queued.
        logger.exception('TASK4B_DISPATCH_UNCERTAIN upload=%s', upload_id)
        ProcessingJob.objects.filter(upload_id=upload_id, status='queued', task_id=token).update(
            stage='dispatch_uncertain', last_error='Queue publish uncertain: ' + type(exc).__name__, updated_at=timezone.now())
        journal(upload_id, 'dispatch_error', task_id=token, reservation_retained=True)
        return False
    journal(upload_id, 'published', task_id=token)
    return True


def set_paused(actor, value):
    if not actor.is_staff:
        raise PermissionError('Staff required')
    with queue_lock():
        if paused() != bool(value):
            event(None, 'queue_paused' if value else 'queue_resumed', actor)


def control_job(actor, upload_id, action):
    """Only the owner may mutate a job. Priority/recovery also require staff."""
    if action in PRIORITIES or action == 'recover':
        if not actor.is_staff:
            raise PermissionError('Staff required')
    elif action != 'cancel':
        raise ValueError('Unknown action')
    with queue_lock():
        if action == 'cancel' and ProcessingJob.objects.filter(upload_id=upload_id, upload__owner=actor, status='running').exists():
            from .cancellation import request_running
            return request_running(actor, upload_id)
        qs = ProcessingJob.objects.filter(upload_id=upload_id, upload__owner=actor)
        if any(f.name == 'deleted_at' for f in Upload._meta.fields):
            qs = qs.filter(upload__deleted_at__isnull=True)
        if action == 'cancel':
            # Under the queue lock no fresh reservation can start. Lock upload
            # first, like the existing retry/delete views, ONLY for a pending row.
            if not qs.exists():
                raise PermissionError('Job not available')
            if not qs.filter(status='queued', task_id='').exists():
                raise ValueError('Only unreserved pending jobs may be cancelled')
            if not Upload.objects.select_for_update().filter(pk=upload_id, owner=actor, status='queued').first():
                raise ValueError('Upload no longer queued')
        job = qs.select_for_update(of=('self',)).first()
        if job is None:
            raise PermissionError('Job not available')
        if job.status != 'queued':
            raise ValueError('Only queued jobs may be changed')
        if action == 'recover':
            if not reservation_recoverable(job, timezone.now()):
                raise ValueError('Reservation not eligible for recovery')
            old = job.task_id
            job.task_id = ''
            job.stage = 'queued'
            job.last_error = ''
            job.save(update_fields=['task_id', 'stage', 'last_error', 'updated_at'])
            event(upload_id, 'reservation_recovered', actor, invalidated_task_id=old)
            return
        if job.task_id:
            raise ValueError('Already reserved; cannot change or cancel')
        if action == 'cancel':
            now = timezone.now()
            job.status = 'failed'  # compatible with existing model; stage distinguishes cancellation
            job.stage = 'cancelled_pending'
            job.last_error = 'Cancelled before dispatch'
            job.finished_at = now
            job.save(update_fields=['status','stage','last_error','finished_at','updated_at'])
            changed = Upload.objects.filter(pk=upload_id, status='queued').update(
                status='failed', error_message='Cancelled before dispatch', finished_at=now)
            if changed != 1:
                raise ValueError('Upload no longer queued')
            event(upload_id, 'cancelled_pending', actor)
        else:
            metrics = dict(job.phase_metrics) if isinstance(job.phase_metrics, dict) else {}
            metrics['_queue_priority'] = action
            job.phase_metrics = metrics
            job.save(update_fields=['phase_metrics','updated_at'])
            event(upload_id, 'priority_changed', actor, priority=action)


def cancel_all_owned(actor):
    """Cancel owner's running and unreserved pending jobs; reserved jobs remain fenced."""
    with queue_lock():
        ids = list(ProcessingJob.objects.filter(upload__owner=actor, upload__deleted_at__isnull=True).filter(Q(status='running') | Q(status='queued', task_id='')).values_list('upload_id', flat=True))
        count = 0
        for uid in ids:
            try:
                with transaction.atomic():
                    control_job(actor, uid, 'cancel')
            except ValueError:
                # A running task may finish before its row can be locked.
                if ProcessingJob.objects.filter(upload_id=uid, status__in=('completed','failed')).exists():
                    continue
                raise
            count += 1
        return count


def reset_all(actor):
    """Stop every file of every owner, so that the worker has nothing left to do.

    Waiting and reserved jobs are cancelled at once. A live worker stops its
    job at the next checkpoint; a job left behind by a dead worker is released.
    Source files stay, and each upload can be retried.
    """
    if not actor.is_staff:
        raise PermissionError('Staff required')
    from .cancellation import MARKER, finish_abandoned
    now = timezone.now()
    cancelled = 0
    with queue_lock():
        for job in ProcessingJob.objects.select_for_update().filter(status='queued'):
            old = job.task_id
            job.status = 'failed'
            job.stage = 'cancelled_pending'
            job.task_id = ''  # a delivery that is already published is ignored
            job.last_error = 'Cancelled before dispatch'
            job.finished_at = now
            job.save(update_fields=['status', 'stage', 'task_id', 'last_error', 'finished_at', 'updated_at'])
            Upload.objects.filter(pk=job.upload_id, status='queued').update(
                status='failed', error_message='Cancelled before dispatch', finished_at=now)
            event(job.upload_id, 'cancelled_pending', actor, invalidated_task_id=old, reset=True)
            cancelled += 1
        for job in ProcessingJob.objects.select_for_update().filter(status='running').exclude(last_error=MARKER):
            job.last_error = MARKER
            job.save(update_fields=['last_error', 'updated_at'])
            event(job.upload_id, 'cancel_requested', actor, task_id=job.task_id, attempt=job.attempt_count, reset=True)
        event(None, 'queue_reset', actor)
    cancelled += finish_abandoned()
    return {'cancelled': cancelled, 'stopping': ProcessingJob.objects.filter(status='running').count()}
