# Deploy SMS to a VPS without Docker

Target: Ubuntu 24.04 LTS, Python 3.12, local PostgreSQL, Gunicorn, Nginx, systemd, and Certbot. This setup uses `sms.startupghar.com`. The deployed project path must be `/srv/sms/sms_back` (contains manage.py). Django serves its dashboard and admin below `/api/`; Nginx returns 404 at `/` until a frontend is installed there. No hosting resources are created by these files.

## 1. Server and source

Point your domain A record to the VPS public IPv4 address. Only add AAAA if IPv6 works on the server. Run these commands on the VPS with a sudo-capable SSH account:

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip postgresql postgresql-contrib nginx certbot python3-certbot-nginx
sudo systemctl enable --now postgresql nginx
sudo adduser --system --group --home /srv/sms sms
sudo install -d -o sms -g sms -m 750 /srv/sms/sms_back
```

Upload the CONTENTS of your local sms_back directory to `/srv/sms/sms_back`. Exclude `.venv`, `.env`, `db.sqlite3`, `staticfiles`, backups and Python caches. Use SCP/SFTP or a private Git checkout. Then:

```bash
sudo chown -R sms:sms /srv/sms/sms_back
sudo -u sms python3 -m venv /srv/sms/sms_back/.venv
cd /srv/sms/sms_back
sudo -u sms .venv/bin/python -m pip install -r requirements.txt
```

Allow your actual SSH port and ports 80/443 in both the provider firewall and server firewall. Keep PostgreSQL 5432 and Gunicorn 8010 private. If using UFW, allow SSH BEFORE enabling it; adjust OpenSSH if using a custom SSH port:

```bash
sudo ufw allow OpenSSH
sudo ufw allow 'Nginx Full'
sudo ufw enable
```

## 2. PostgreSQL

Generate a database password locally on the VPS, save it in your password manager, and use it in the PostgreSQL password prompt and production environment file. Hex characters avoid URL escaping issues:

```bash
python3 -c 'import secrets; print(secrets.token_hex(32))'
sudo -u postgres createuser --pwprompt --no-superuser --no-createdb --no-createrole sms_app
sudo -u postgres createdb --owner=sms_app sms
```

The role owns only the SMS database. Keep the default local-only PostgreSQL network binding; no public database port is needed. SMS uses PostgreSQL in both development and production, with no SQLite fallback. A leftover `db.sqlite3` file is ignored and is not deleted. Production starts with an empty PostgreSQL database; existing SQLite data is NOT automatically copied. To preserve development data, export/import it deliberately before launch, verify user permissions and row counts, and keep a backup of the original SQLite file.

## 3. Production environment

```bash
sudo install -d -o root -g sms -m 750 /etc/sms
sudo install -o root -g sms -m 640 deploy/production.env.example /etc/sms/sms.env
python3 -c 'import secrets; print(secrets.token_hex(48))'
sudoedit /etc/sms/sms.env
```

Replace the secret placeholder with the generated secret and replace the database password. The supplied host values are set for `sms.startupghar.com`. Keep secrets out of Git. Do not copy development `.env` to the server. The app reads `/etc/sms/sms.env` when DJANGO_ENV_FILE points there; environment variables take precedence.

```bash
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py check --deploy
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py check_database
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py migrate --noinput
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py collectstatic --noinput
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py createsuperuser
```

HSTS starts at one hour. Django may report W005/W021 because HSTS subdomain coverage and browser preloading are deliberately disabled. Review those choices when your domain and HTTPS are stable; all other deployment warnings need investigation. No uploaded media exists in this version; WhiteNoise serves the collected admin and dashboard assets.

## 4. Gunicorn service and HTTPS

```bash
sudo cp deploy/sms.service /etc/systemd/system/sms.service
sudo systemctl daemon-reload
sudo systemctl enable --now sms
sudo systemctl status sms
sudo cp deploy/nginx.conf /etc/nginx/sites-available/sms
sudoedit /etc/nginx/sites-available/sms
```

The supplied Nginx config already uses the configured hostname. Enable the site:

```bash
sudo ln -s /etc/nginx/sites-available/sms /etc/nginx/sites-enabled/sms
sudo nginx -t
sudo systemctl reload nginx
sudo certbot --nginx -d sms.startupghar.com --redirect
sudo certbot renew --dry-run
```

Until Certbot adds HTTPS, Django redirects HTTP to HTTPS and the public app will not be usable. Do not disable secure settings to work around this. Certbot uses Nginx's ACME challenge handling for certificate issuance. Nginx replaces the forwarded protocol header, and Gunicorn only listens on localhost; keep that pairing when trusting proxy headers.

Verify from outside the VPS:

```bash
curl -I http://sms.startupghar.com/api/login/
curl -I https://sms.startupghar.com/api/login/
```

Expect HTTP to redirect and HTTPS to return 200. Open `/api/admin/`, check CSS loads, create an organization user, then use a private browser window to log in at `/api/login/`, create an organization and branch, and confirm they survive an app restart. `/` currently returns 404 and is reserved for the future frontend; place its static build or frontend reverse proxy in Nginx's root location when ready.

## 5. Backups and restore drills

```bash
sudo bash deploy/backup.sh
sudo cp deploy/sms-backup.service deploy/sms-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sms-backup.timer
sudo systemctl list-timers sms-backup.timer
```

Backups are private custom-format dumps in `/var/backups/sms`, daily around 02:00 UTC. No automatic deletion is performed. Monitor disk usage and arrange encrypted off-server copies with a retention policy; local disk copies alone do not protect against VPS loss. Also back up `/etc/sms/sms.env` securely. For point-in-time recovery, add managed PostgreSQL backups or a WAL backup solution.

Test restoration into a NEW database, not the live one:

```bash
sudo -u postgres createdb --owner=sms_app sms_restore_test
sudo cat /var/backups/sms/YOUR_BACKUP.dump | sudo -u postgres pg_restore --exit-on-error --no-owner --no-acl --role=sms_app --dbname=sms_restore_test
sudo -u postgres psql --dbname=sms_restore_test -c 'SELECT count(*) FROM organizations_organization;'
```

A real recovery requires stopping SMS, preserving the damaged database, restoring a verified backup to a fresh database, pointing DATABASE_URL to it, and restarting and testing. Never blindly restore over live data.

## 6. Updates and diagnostics

Upload reviewed changes, then run:

```bash
cd /srv/sms/sms_back
sudo bash deploy/update.sh
sudo journalctl -u sms -n 100 --no-pager
sudo journalctl -u sms-backup -n 100 --no-pager
sudo nginx -t
```

The update script installs dependencies, checks production settings, creates a database backup, runs migrations and collectstatic, then restarts Gunicorn. Database migrations may require a maintenance window. Keep the prior source release and backup; schema changes are not always reversible, so rollback needs a plan for that release. Never run Django's development server in production.

References: [Django deployment checklist](https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/), [WhiteNoise setup](https://whitenoise.readthedocs.io/en/stable/django.html), [Nginx proxy headers](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_set_header), [PostgreSQL pg_dump](https://www.postgresql.org/docs/current/app-pgdump.html).

## Diagnose database selection on the existing VPS

Use the exact same environment file as the service, even when running commands manually:

```bash
cd /srv/sms/sms_back
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py check_database
```

This prints the database engine, name, host, port and user, then tests a real connection. It never prints the password or full URL. Missing DATABASE_URL or a non-PostgreSQL URL stops startup with a clear configuration error. Changing DJANGO_DEBUG never changes the database backend. Set the real PostgreSQL credentials in `/etc/sms/sms.env`; changing settings does not transfer data from SQLite.

After uploading the updated files, run check_database, then migrate using the command above and restart `sudo systemctl restart sms`. If settings are still different, inspect any service overrides locally with `sudo systemctl cat sms`: process environment overrides values from the environment file. Do not post secret values in logs or chat.
