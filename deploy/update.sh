#!/usr/bin/env bash
# Run as root after uploading/reviewing updated code. No automatic git pull.
set -euo pipefail
cd /srv/sms/sms_back
sudo -u sms .venv/bin/python -m pip install -r requirements.txt
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py check --deploy --fail-level ERROR
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py check_database
# Pause writes for the backup and schema migration. On failure, inspect logs before restarting.
if systemctl is-active --quiet sms-worker.timer; then
    systemctl stop sms-worker.timer
fi
if systemctl cat sms-worker.service >/dev/null 2>&1; then
    systemctl stop sms-worker.service
fi
systemctl stop sms
bash deploy/backup.sh
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py migrate --noinput
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py collectstatic --noinput
systemctl restart sms
systemctl is-active --quiet sms
# Replace the legacy minute timer with a supervised continuous sender.
if systemctl cat sms-worker.timer >/dev/null 2>&1; then
    systemctl disable --now sms-worker.timer
fi
install -m 644 deploy/sms-worker.service /etc/systemd/system/sms-worker.service
systemctl daemon-reload
systemctl enable --now sms-worker.service
systemctl is-active --quiet sms-worker.service
