from django.core.management.base import BaseCommand
from organizations.sms_automation import generate_scheduled, dispatch_pending


class Command(BaseCommand):
    help = 'Generate enabled reminders and dispatch due messages once. Run every minute.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=100)
        parser.add_argument('--generate-only', action='store_true', help='Create due reminders without sending SMS.')

    def handle(self, *args, **options):
        if not 1 <= options['limit'] <= 1000: raise ValueError('Limit must be between 1 and 1000.')
        generate_scheduled()
        processed = 0 if options['generate_only'] else dispatch_pending(limit=options['limit'])
        self.stdout.write(f'Processed {processed} SMS messages.')
