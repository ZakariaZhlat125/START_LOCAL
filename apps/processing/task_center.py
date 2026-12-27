from math import ceil
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count
from django.shortcuts import render, get_object_or_404, redirect
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_http_methods
from apps.audit.models import AuditEvent
from apps.ingestion.models import ProcessingJob
from .task_state import health_state
from .cancellation import lifecycle, CANCELLED_STAGES, MARKER
from .queue_manager import cancel_all_owned, reset_all
from .queue_manager import pending_jobs, occupied_jobs, paused, set_paused, control_job
from .queue_policy import priority, queue_key, reservation_recoverable, typical_seconds, estimated_wait


def visible_jobs(user):
    qs = ProcessingJob.objects.filter(upload__owner=user)
    if any(f.name == 'deleted_at' for f in ProcessingJob._meta.get_field('upload').related_model._meta.fields):
        qs = qs.filter(upload__deleted_at__isnull=True)
    return qs


@login_required
@require_http_methods(['GET', 'POST'])
@csrf_protect
@never_cache
def task_center(request):
    if request.method == 'POST':
        action = request.POST.get('action', '')
        done = 'تم حفظ إجراء إدارة الطابور.'
        try:
            if action in ('pause', 'resume'):
                set_paused(request.user, action == 'pause')
            elif action == 'cancel_all':
                if request.POST.get('confirm_cancel_all') != 'YES':
                    raise ValueError('Confirmation required')
                cancel_all_owned(request.user)
            elif action == 'reset_all':
                if request.POST.get('confirm_reset_all') != 'YES':
                    raise ValueError('Confirmation required')
                result = reset_all(request.user)
                done = f"تم إيقاف {result['cancelled']} ملف."
                if result['stopping']:
                    done += ' يتوقف الملف الجاري الآن عند أقرب نقطة آمنة، وقد يستغرق ذلك دقيقة أو دقيقتين.'
                else:
                    done += ' عاد عامل المعالجة إلى الصفر وهو جاهز لملف جديد.'
            else:
                upload_id = int(request.POST.get('upload_id', '0'))
                control_job(request.user, upload_id, action)
        except (PermissionError, ValueError):
            messages.warning(request, 'تعذر تنفيذ الإجراء: تحقق من الصلاحيات وحالة المهمة وحدّث الصفحة.')
        else:
            messages.success(request, done)
        return redirect('task_center')
    now = timezone.now()
    qs = visible_jobs(request.user)
    counts = {row['status']: row['total'] for row in qs.values('status').annotate(total=Count('pk'))}
    counts['cancelled'] = qs.filter(status='failed', stage__in=CANCELLED_STAGES).count()
    counts['cancelling'] = qs.filter(status='running', last_error=MARKER).count()
    counts['running'] = counts.get('running', 0) - counts['cancelling']
    counts['failed'] = counts.get('failed', 0) - counts['cancelled']
    status = request.GET.get('status', '')
    if status not in ('queued', 'running', 'completed', 'failed', 'cancelled', 'cancelling'):
        status = ''
    if status == 'cancelled':
        listing = qs.filter(status='failed', stage__in=CANCELLED_STAGES)
    elif status == 'cancelling':
        listing = qs.filter(status='running', last_error=MARKER)
    elif status == 'running':
        listing = qs.filter(status='running').exclude(last_error=MARKER)
    elif status == 'failed':
        listing = qs.filter(status='failed').exclude(stage__in=CANCELLED_STAGES)
    else:
        listing = qs.filter(status=status) if status else qs
    search = request.GET.get('q', '').strip()[:255]
    if search:
        listing = listing.filter(upload__original_filename__icontains=search)
    queue_paused = paused()
    ordered = sorted(pending_jobs().only('pk','phase_metrics'), key=queue_key)
    positions = {row.pk: idx for idx, row in enumerate(ordered, 1)}
    active = list(occupied_jobs().only('pk','status','started_at','updated_at','stage','task_id')[:2])
    # User-specific history avoids revealing other owners' processing times.
    samples = list(qs.filter(status='completed', elapsed_ms__gt=0).order_by('-finished_at').values_list('elapsed_ms', flat=True)[:20])
    typical = typical_seconds([x / 1000 for x in samples])
    active_seconds = 0
    if len(active) > 1:
        active_seconds = None
    elif active:
        current = active[0]
        if current.status == 'queued':
            active_seconds = None if reservation_recoverable(current, now) or current.stage == 'dispatch_uncertain' else typical
        elif current.started_at and typical:
            elapsed = max(0, (now-current.started_at).total_seconds())
            active_seconds = typical-elapsed if elapsed < typical else None
        else:
            active_seconds = None
    page = Paginator(listing.select_related('upload').order_by('-updated_at', '-pk'), 25).get_page(request.GET.get('page'))
    for job in page:
        job.lifecycle = lifecycle(job.status, job.stage, job.last_error)
        job.health = health_state(job.status, job.heartbeat_at, job.updated_at, now)
        job.queue_priority = priority(job.phase_metrics)
        job.queue_position = positions.get(job.pk)
        job.reserved = job.status == 'queued' and bool(job.task_id)
        job.can_recover = request.user.is_staff and reservation_recoverable(job, now)
        wait = estimated_wait(job.queue_position or 0, typical, active_seconds, queue_paused)
        job.wait_minutes = ceil(wait / 60) if wait is not None else None
    return render(request, 'processing/task_center.html', {'page': page, 'counts': counts,
        'selected_status': status, 'search': search, 'queue_paused': queue_paused,
        'typical_minutes': round(typical / 60, 1) if typical is not None else None,
        'refresh': bool(counts.get('queued') or counts.get('running') or counts.get('cancelling'))})


@login_required
@require_GET
@never_cache
def task_history(request, upload_id):
    job = get_object_or_404(visible_jobs(request.user).select_related('upload'), upload_id=upload_id)
    job.lifecycle = lifecycle(job.status, job.stage, job.last_error)
    events = AuditEvent.objects.filter(entity_type='Upload', entity_id=str(upload_id), action__startswith='task4.').order_by('-created_at', '-pk')
    return render(request, 'processing/task_history.html', {'job': job, 'page': Paginator(events, 50).get_page(request.GET.get('page')),
        'refresh': job.status in ('queued','running')})
