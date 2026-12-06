from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.utils import DatabaseError


class Command(BaseCommand):
    help = 'Show the SQLite database path and verify connectivity.'

    def handle(self, *args, **options):
        self.stdout.write(f"Engine: {connection.settings_dict['ENGINE']}")
        self.stdout.write(f"Database: {connection.settings_dict['NAME']}")
        if connection.vendor != 'sqlite':
            raise CommandError('SMS requires SQLite.')
        try:
            with connection.cursor() as cursor:
                cursor.execute('SELECT 1')
                cursor.fetchone()
        except DatabaseError:
            raise CommandError('SQLite connection failed. Check that the database directory exists and the sms user can write to both the directory and database file.') from None
        self.stdout.write(self.style.SUCCESS('SQLite connection successful.'))
