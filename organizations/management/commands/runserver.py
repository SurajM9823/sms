"""Supervise the SMS sender alongside Django's development server."""
import os
import atexit
import subprocess
import sys
from django.conf import settings
from django.contrib.staticfiles.management.commands.runserver import Command as StaticRunserver


class Command(StaticRunserver):
    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument('--no-sms-worker', action='store_true', help='Run without the development SMS sender.')

    def inner_run(self, *args, **options):
        worker = None
        def shutdown():
            if worker is not None and worker.poll() is None:
                worker.terminate()
                try: worker.wait(timeout=25)
                except subprocess.TimeoutExpired:
                    worker.kill(); worker.wait()
        try:
            if not options.get('no_sms_worker'):
                worker = subprocess.Popen([sys.executable, str(settings.BASE_DIR / 'manage.py'), 'process_sms', '--watch'],
                    cwd=settings.BASE_DIR, creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
                atexit.register(shutdown)
                self.stdout.write('SMS queue worker started with the development server.')
            return super().inner_run(*args, **options)
        finally:
            shutdown()
            atexit.unregister(shutdown)
