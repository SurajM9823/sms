# SMS backend ? initial organization setup

Django 5.2, SQLite, and a responsive Django-template dashboard with a React-style layout. This first version does not include a React application or REST API.

## Run locally (PowerShell)

```powershell
cd sms_back
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python manage.py check_database
.\.venv\Scripts\python manage.py migrate
.\.venv\Scripts\python manage.py createsuperuser
.\.venv\Scripts\python manage.py runserver
```

1. Open http://127.0.0.1:8000/api/admin/ and sign in as the superuser.
2. Under Users, add an account and password. Keep Organization user enabled. Leave Staff status and Superuser status disabled for organization users.
3. Sign out, then open http://127.0.0.1:8000/api/login/ using the new account.
4. Create the organization, then add its branches from the dashboard.

Each account owns one organization. Branch codes must be unique within an organization. Ownership comes from the logged-in session, never submitted form fields. No public account registration. Organization users cannot access Django admin.

Run checks: `python manage.py check` and `python manage.py test`.

Before deployment, set DJANGO_SECRET_KEY to a private random value, DJANGO_DEBUG=0 and DJANGO_ALLOWED_HOSTS to your hostnames; configure HTTPS, secure cookies, static file serving, a production database and a production application server. Local defaults are for development only. No default admin password is shipped.

## VPS deployment (no Docker)

Production uses `https://sms.startupghar.com/api/` for the Django dashboard, with admin at `/api/admin/`. The web root is reserved for a future frontend. See [deploy/DEPLOYMENT.md](deploy/DEPLOYMENT.md) for SQLite, production environment, Gunicorn, Nginx, HTTPS, systemd, updates and backup setup. Local development uses `sms_back/db.sqlite3` automatically. SQLite is the only backend. DATABASE_URL is ignored.
#
# sms_front

## Project requirements and development plan

See [Showroom CRM project requirements](docs/requirements/README.md) for the module specification, open business decisions, current implementation gaps and the proposed order of development. This is the planning baseline for extending the existing system one workflow at a time.

