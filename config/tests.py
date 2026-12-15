import os
import subprocess
import sys
from pathlib import Path
from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parent.parent

class ProductionSettingsTests(SimpleTestCase):
    def run_settings(self, **overrides):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith('DJANGO_') and key not in ('DATABASE_URL', 'SQLITE_DB_PATH', 'REDIS_URL')}
        env.update(DJANGO_ENV_FILE=str(ROOT / '.nonexistent-test-env'), DJANGO_DEBUG='0',
                   DJANGO_SECRET_KEY='test-only-abcdef0123456789-' * 4,
                   DJANGO_ALLOWED_HOSTS='sms.startupghar.com',
                   REDIS_URL='redis://127.0.0.1:6379/0',
                   DATABASE_URL='postgresql://sms:password@127.0.0.1:5432/sms')
        env.update(overrides)
        return subprocess.run([sys.executable, '-c',
            "from config import settings as s; "
            "assert s.SESSION_COOKIE_SECURE == (not s.DEBUG); "
            "assert s.CSRF_COOKIE_SECURE == (not s.DEBUG); "
            "assert s.SECURE_SSL_REDIRECT == (not s.DEBUG); "
            "assert s.DATABASES['default']['ENGINE'] == 'django.db.backends.sqlite3'"],
            cwd=ROOT, env=env, capture_output=True, text=True)

    def test_production_defaults(self):
        result = self.run_settings()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_secret_is_rejected(self):
        result = self.run_settings(DJANGO_SECRET_KEY='')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('DJANGO_SECRET_KEY', result.stderr)

    def test_wildcard_host_is_rejected(self):
        result = self.run_settings(DJANGO_ALLOWED_HOSTS='*')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('DJANGO_ALLOWED_HOSTS', result.stderr)

    def test_development_also_uses_sqlite(self):
        result = self.run_settings(DJANGO_DEBUG='1')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_database_url_cannot_select_another_backend(self):
        for debug in ['0', '1']:
            with self.subTest(debug=debug):
                result = self.run_settings(DJANGO_DEBUG=debug, DATABASE_URL='postgresql://ignored/db')
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_database_url_is_needed(self):
        result = self.run_settings(DATABASE_URL='')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_relative_database_path_is_rejected(self):
        result = self.run_settings(SQLITE_DB_PATH='relative/db.sqlite3')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('absolute', result.stderr)


class SQLiteBackupTests(SimpleTestCase):
    def test_backup_preserves_data_and_does_not_overwrite(self):
        import sqlite3
        from contextlib import closing
        import tempfile
        from io import StringIO
        from django.core.management import call_command, CommandError
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source.sqlite3'
            backup = Path(directory) / 'backup.sqlite3'
            with closing(sqlite3.connect(source)) as db:
                db.execute('CREATE TABLE sample (name TEXT)')
                db.execute("INSERT INTO sample VALUES ('organization')")
                db.commit()
            with self.settings(DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': source}}):
                call_command('backup_database', str(backup), stdout=StringIO())
                with closing(sqlite3.connect(backup)) as db:
                    self.assertEqual(db.execute('SELECT name FROM sample').fetchone(), ('organization',))
                with self.assertRaises(CommandError):
                    call_command('backup_database', str(backup))
                with self.assertRaises(CommandError):
                    call_command('backup_database', str(source))
