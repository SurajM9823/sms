import signal
import time
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from organizations.sms_worker import run_cycle


class Command(BaseCommand):
    help = 'Generate enabled reminders and dispatch due messages once. Run every minute.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=100)
        parser.add_argument('--generate-only', action='store_true', help='Create due reminders without sending SMS.')
        parser.add_argument('--watch', action='store_true', help='Keep processing due messages until stopped.')
        parser.add_argument('--poll-seconds', type=int, default=5)

    def handle(self, *args, **options):
        if not 1 <= options['limit'] <= 1000: raise CommandError('Limit must be between 1 and 1000.')
        if not 1 <= options['poll_seconds'] <= 60: raise CommandError('Poll seconds must be between 1 and 60.')
        stopped = False
        def stop(signum, frame):
            nonlocal stopped
            stopped = True
        old_handler = signal.signal(signal.SIGTERM, stop) if options['watch'] else None
        try:
            while not stopped:
                close_old_connections()
                processed = run_cycle(limit=options['limit'], generate_only=options['generate_only'], should_stop=lambda: stopped)
                if not options['watch'] or processed:
                    self.stdout.write('Another SMS worker is processing the queue.' if processed is None else f'Processed {processed} SMS messages.')
                if not options['watch']: break
                deadline = time.monotonic() + options['poll_seconds']
                while not stopped and time.monotonic() < deadline: time.sleep(min(0.25, max(0, deadline - time.monotonic())))
        except KeyboardInterrupt:
            pass
        finally:
            if old_handler is not None: signal.signal(signal.SIGTERM, old_handler)
