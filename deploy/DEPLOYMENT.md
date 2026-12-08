# Deploy SMS to a VPS without Docker

Target: Ubuntu 24.04 LTS, Python 3.12, SQLite, Gunicorn, Nginx, systemd, and Certbot. This setup uses `sms.startupghar.com`. The deployed project path must be `/srv/sms/sms_back` (contains manage.py). Django serves its dashboard and admin below `/api/`; Nginx serves the React build at `/` from `/var/www/sms-front`. No hosting resources are created by these files.

## 1. Server and source

Point your domain A record to the VPS public IPv4 address. Only add AAAA if IPv6 works on the server. Run these commands on the VPS with a sudo-capable SSH account:

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip nginx certbot python3-certbot-nginx
sudo systemctl enable --now nginx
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

Allow your actual SSH port and ports 80/443 in both the provider firewall and server firewall. Keep Gunicorn 8010 private. SQLite has no network port. If using UFW, allow SSH BEFORE enabling it; adjust OpenSSH if using a custom SSH port:

```bash
sudo ufw allow OpenSSH
sudo ufw allow 'Nginx Full'
sudo ufw enable
```

## 2. SQLite storage

SQLite is the only database backend in development and production. No database server, username, password, or DATABASE_URL is needed. Production stores the file outside the source tree so code uploads cannot overwrite it:

```bash
sudo install -d -o sms -g sms -m 750 /var/lib/sms
```

The sms user must be able to write to both the directory and the database file (SQLite also creates journal files). Keep this directory on local persistent disk, not a network filesystem. Set `SQLITE_DB_PATH=/var/lib/sms/db.sqlite3` in the production environment file. Do not change this path between deployments or you will open a different database.

If you already have a SQLite database containing real data, stop the application and use the backup command below with the OLD database path, then install the resulting backup at `/var/lib/sms/db.sqlite3` owned by sms:sms before restarting. Do not overwrite an existing production database. Any previous PostgreSQL data needs a separate, verified export/import; changing settings does not copy it.

## 3. Production environment

```bash
sudo install -d -o root -g sms -m 750 /etc/sms
sudo install -o root -g sms -m 640 deploy/production.env.example /etc/sms/sms.env
python3 -c 'import secrets; print(secrets.token_hex(48))'
sudoedit /etc/sms/sms.env
```

Replace the secret placeholder with the generated secret and set SQLITE_DB_PATH=/var/lib/sms/db.sqlite3. The supplied host values are set for `sms.startupghar.com`. Keep secrets out of Git. Do not copy development `.env` to the server. The app reads `/etc/sms/sms.env` when DJANGO_ENV_FILE points there; environment variables take precedence.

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

Backups are private SQLite files in `/var/backups/sms`, daily around 02:00 UTC. No automatic deletion is performed. Monitor disk usage and arrange encrypted off-server copies with a retention policy; local disk copies alone do not protect against VPS loss. Also back up `/etc/sms/sms.env` securely. Backups use SQLite online backup, followed by an integrity check. Monitor backup service failures.

Test backups with Python's sqlite3 module and `PRAGMA integrity_check`. For recovery, stop SMS first and restore a verified backup to a NEW filename. For example, choose an unused recovery name:

```bash
sudo systemctl stop sms
sudo install -o sms -g sms -m 640 /var/backups/sms/YOUR_BACKUP.sqlite3 /var/lib/sms/recovered.sqlite3
sudoedit /etc/sms/sms.env
# Set SQLITE_DB_PATH=/var/lib/sms/recovered.sqlite3
sudo systemctl start sms
```

Verify login and organization/branch data. Preserve the old database and its journal files until recovery is confirmed. Do not copy a live SQLite database file directly; use the backup command.

## 6. Updates and diagnostics

Upload reviewed changes, then run:

```bash
cd /srv/sms/sms_back
sudo bash deploy/update.sh
sudo journalctl -u sms -n 100 --no-pager
sudo journalctl -u sms-backup -n 100 --no-pager
sudo nginx -t
```

The update script installs dependencies, checks production settings and the database connection, stops Gunicorn to pause writes, creates a database backup, runs migrations and collectstatic, then restarts Gunicorn. If it fails after stopping the service, resolve the error before restarting. Database migrations may require a maintenance window. Keep the prior source release and backup; schema changes are not always reversible, so rollback needs a plan for that release. Never run Django's development server in production.

## Diagnose the selected database

```bash
cd /srv/sms/sms_back
sudo -u sms env DJANGO_DEBUG=0 DJANGO_ENV_FILE=/etc/sms/sms.env .venv/bin/python manage.py check_database
```

This prints `django.db.backends.sqlite3` and the absolute database path, then checks connectivity. DATABASE_URL is ignored even if a previous PostgreSQL value remains in the environment; remove that unused variable to keep configuration clear. DEBUG does not select the database backend. Use the same DJANGO_ENV_FILE for migrations, admin creation and the service.

References: [Django deployment checklist](https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/), [WhiteNoise setup](https://whitenoise.readthedocs.io/en/stable/django.html).


## React frontend and session API

Deploy the backend changes containing `organizations/auth_api.py` and the `/api/auth/` routes, then use the existing backend update process. No database migration is needed for these authentication endpoints.

Build the sibling `sms_font` project with Node 24:

```bash
cd /path/to/sms_font
npm ci
npm run lint
npm run build
```

Upload the contents of `dist/` to `/var/www/sms-front/` on the VPS. Ensure Nginx can read these files. Apply the `root`, `index` and `location /` portions from `deploy/nginx.conf` to the ACTIVE HTTPS server block. Preserve Certbot certificate directives and the existing `/api/` proxy. Do not replace a working HTTPS configuration with the HTTP-only template.

```bash
sudo nginx -t
sudo systemctl reload nginx
```

Open https://sms.startupghar.com/ and sign in using an existing branch or organization account. Profile is available in the sidebar and user menu. Authentication uses same-origin HttpOnly Django session cookies and CSRF protection. All authenticated roles can open React pages; existing Django management restrictions remain enforced.

Verify `/api/auth/me/` returns JSON 401 when signed out, then verify login, refresh, profile and logout in the browser. See `sms_font/README.md` for request/response documentation. Branches, employees and work reports now use the workspace API; deploy migrations 0003 and 0004 before the new frontend. Customer, sales and SMS forms remain browser-local. See WORKSPACE_API.md for the endpoint and permission documentation.
