#!/usr/bin/env bash
# Run as root. Consistent SQLite backup; destination is private to root.
set -euo pipefail
umask 077
install -d -m 700 /var/backups/sms
backup="/var/backups/sms/sms-$(date -u +%Y%m%dT%H%M%S)-$$.sqlite3"
cd /srv/sms/sms_back
env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py backup_database "$backup"
