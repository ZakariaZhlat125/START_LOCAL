"""Pure policies for the persistent queue; no OCR settings are changed."""
from datetime import timedelta
from statistics import median

PRIORITIES = {'low': 0, 'normal': 1, 'high': 2}
RESERVATION_SECONDS = 120
POLL_SECONDS = 3


def priority(metrics):
    value = (metrics or {}).get('_queue_priority', 'normal') if isinstance(metrics, dict) else 'normal'
    return value if isinstance(value, str) and value in PRIORITIES else 'normal'


def queue_key(job):
    return (-PRIORITIES[priority(job.phase_metrics)], job.pk)


def reservation_recoverable(job, now):
    return (job.status == 'queued' and bool(job.task_id) and job.updated_at is not None
            and now - job.updated_at >= timedelta(seconds=RESERVATION_SECONDS))


def typical_seconds(samples):
    valid = [float(x) for x in samples if x is not None and float(x) > 0]
    return median(valid) if len(valid) >= 3 else None


def estimated_wait(position, typical, active_seconds, paused):
    # Position excludes an active/reserved job; estimate is advisory, not an SLA.
    if paused or typical is None or active_seconds is None or position < 1:
        return None
    return round(active_seconds + (position - 1) * typical)
