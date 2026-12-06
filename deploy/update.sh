#!/usr/bin/env bash
# Run as root after uploading/reviewing updated code. No automatic git pull.
set -euo pipefail
cd /srv/sms/sms_back
sudo -u sms .venv/bin/python -m pip install -r requirements.txt
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py check --deploy --fail-level ERROR
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py check_database
# Back up before changing the schema.
bash deploy/backup.sh
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py migrate --noinput
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py collectstatic --noinput
systemctl restart sms
systemctl is-active --quiet sms
