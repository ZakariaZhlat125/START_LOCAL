"""Pure task-state policy. A stale signal is advisory, never a retry instruction."""
from datetime import timedelta

HEARTBEAT_SECONDS = 15
STALE_SECONDS = 90
QUEUED_SECONDS = 600


def delivery_allowed(status, saved_id, delivered_id):
    return status == 'queued' and bool(saved_id) and saved_id == delivered_id


def needs_cleanup(status, attempts):
    return status == 'failed' or (status == 'queued' and attempts > 0)


def health_state(status, heartbeat, updated, now):
    if status == 'running':
        if heartbeat is None or now - heartbeat > timedelta(seconds=STALE_SECONDS):
            return 'heartbeat_stale'
        return 'alive'
    if status == 'queued':
        if updated is not None and now - updated > timedelta(seconds=QUEUED_SECONDS):
            return 'queued_long'
        return 'queued'
    return status


def progress_event(old_stage, old_progress, new_stage, new_progress):
    return old_stage != new_stage or new_progress // 10 > old_progress // 10
