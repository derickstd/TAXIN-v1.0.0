import time

from django.apps import apps
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Run scheduled background jobs in a dedicated process.'

    def handle(self, *args, **options):
        scheduler = apps.get_app_config('core')._start_scheduler()
        self.stdout.write(self.style.SUCCESS('Scheduler is running.'))
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            scheduler.shutdown(wait=False)
            self.stdout.write('Scheduler stopped.')
