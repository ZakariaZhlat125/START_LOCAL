"""Phase 4A: advisory only. Automatic crash recovery is Phase 5."""
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from apps.ingestion.models import ProcessingJob
from apps.processing.task_state import health_state

class Command(BaseCommand):
    help = 'Read-only heartbeat/queue diagnostics. No retry or state mutation.'
    def add_arguments(self, parser):
        parser.add_argument('--minutes', type=int, default=30, help='Legacy option; fixed Phase 4 thresholds are used.')
        parser.add_argument('--apply', action='store_true')
    def handle(self, *args, **options):
        if options['apply']:
            raise CommandError('Automatic state recovery is disabled in Phase 4A. No records changed.')
        now = timezone.now()
        for job in ProcessingJob.objects.filter(status__in=('queued','running')).order_by('pk').iterator():
            state = health_state(job.status, job.heartbeat_at, job.updated_at, now)
            self.stdout.write(f'upload={job.upload_id} state={state} stage={job.stage} progress={job.progress}% heartbeat={job.heartbeat_at}')
        self.stdout.write('READ_ONLY: stale heartbeat is not proof of a crashed task.')
