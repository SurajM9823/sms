#!/usr/bin/env bash
# Run as root. Uses local PostgreSQL peer authentication, no password in process arguments.
set -euo pipefail
umask 077
install -d -m 700 /var/backups/sms
backup="/var/backups/sms/sms-$(date -u +%Y%m%dT%H%M%S)-$$.dump"
tmp="${backup}.partial"
trap 'rm -f -- "$tmp"' EXIT
sudo -u postgres pg_dump --format=custom --no-owner --no-acl sms > "$tmp"
mv -- "$tmp" "$backup"
printf 'Backup saved: %s\n' "$backup"
