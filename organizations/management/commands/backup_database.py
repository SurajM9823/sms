import sqlite3
from contextlib import closing
from pathlib import Path
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Back up SQLite consistently using its online backup API.'

    def add_arguments(self, parser):
        parser.add_argument('destination', type=Path)

    def handle(self, *args, **options):
        source = Path(settings.DATABASES['default']['NAME']).resolve()
        destination = options['destination'].resolve()
        if not source.is_file():
            raise CommandError('Source database does not exist. Run migrations first.')
        if destination == source or destination.exists():
            raise CommandError('Use a new backup destination, different from the source database.')
        try:
            # Exclusive creation prevents accidentally overwriting an existing backup.
            with destination.open('xb'):
                pass
        except OSError as exc:
            raise CommandError(f'Cannot create backup: {exc}') from None
        try:
            with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as src:
                with closing(sqlite3.connect(destination)) as dst:
                    src.backup(dst)
                    if dst.execute('PRAGMA integrity_check').fetchone() != ('ok',):
                        raise CommandError('Backup integrity check failed.')
        except (sqlite3.Error, CommandError) as exc:
            destination.unlink(missing_ok=True)
            raise CommandError(f'Backup failed: {exc}') from None
        self.stdout.write(self.style.SUCCESS(f'Backup saved: {destination}'))
