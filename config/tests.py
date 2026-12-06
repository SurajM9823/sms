import os
import subprocess
import sys
from pathlib import Path
from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parent.parent

class ProductionSettingsTests(SimpleTestCase):
    def run_settings(self, **overrides):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith('DJANGO_') and key != 'DATABASE_URL'}
        env.update(DJANGO_ENV_FILE=str(ROOT / '.nonexistent-test-env'), DJANGO_DEBUG='0',
                   DJANGO_SECRET_KEY='test-only-abcdef0123456789-' * 4,
                   DJANGO_ALLOWED_HOSTS='sms.startupghar.com',
                   DATABASE_URL='postgresql://sms:password@127.0.0.1:5432/sms')
        env.update(overrides)
        return subprocess.run([sys.executable, '-c',
            "from config import settings as s; "
            "assert s.SESSION_COOKIE_SECURE == (not s.DEBUG); "
            "assert s.CSRF_COOKIE_SECURE == (not s.DEBUG); "
            "assert s.SECURE_SSL_REDIRECT == (not s.DEBUG); "
            "assert s.DATABASES['default']['ENGINE'] == 'django.db.backends.postgresql'"],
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

    def test_sqlite_is_rejected_in_production(self):
        result = self.run_settings(DATABASE_URL='sqlite:///db.sqlite3')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('PostgreSQL', result.stderr)

    def test_development_also_uses_postgresql(self):
        result = self.run_settings(DJANGO_DEBUG='1')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_sqlite_is_rejected_in_development(self):
        result = self.run_settings(DJANGO_DEBUG='1', DATABASE_URL='sqlite:///db.sqlite3')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('PostgreSQL', result.stderr)

    def test_missing_url_is_rejected_in_both_modes(self):
        for debug in ['0', '1']:
            with self.subTest(debug=debug):
                result = self.run_settings(DJANGO_DEBUG=debug, DATABASE_URL='')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('DATABASE_URL is required', result.stderr)
