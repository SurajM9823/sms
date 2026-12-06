from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.utils import DatabaseError


class Command(BaseCommand):
    help = 'Show the configured database and verify PostgreSQL connectivity (no passwords).'

    def handle(self, *args, **options):
        config = connection.settings_dict
        for label, key in [('Engine', 'ENGINE'), ('Database', 'NAME'), ('Host', 'HOST'),
                           ('Port', 'PORT'), ('User', 'USER')]:
            self.stdout.write(f'{label}: {config.get(key) or "(default)"}')
        if connection.vendor != 'postgresql':
            raise CommandError('SMS requires PostgreSQL.')
        try:
            with connection.cursor() as cursor:
                cursor.execute('SELECT 1')
                cursor.fetchone()
        except DatabaseError:
            # Driver messages can contain credentials supplied in connection options.
            raise CommandError(
                'PostgreSQL connection failed. Check the database service, database name, '
                'user, password, network access and DATABASE_URL in the selected environment.'
            ) from None
        self.stdout.write(self.style.SUCCESS('PostgreSQL connection successful.'))
