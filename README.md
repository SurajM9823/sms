# SMS backend

Django 5.2 and SQLite backend for the React workspace, with authenticated workspace APIs and Django admin. Channels provides local WebSocket chat using the in-memory channel layer in DEBUG.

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

Production uses Daphne/ASGI behind Nginx for the React workspace, `/api/` endpoints and `/ws/` chat. Redis is required for production channel delivery; keep it private and configure `REDIS_URL`. See [deploy/DEPLOYMENT.md](deploy/DEPLOYMENT.md) for SQLite, production environment, Daphne, Redis, Nginx, HTTPS, systemd, updates and backup setup. Local development uses `sms_back/db.sqlite3` automatically. SQLite is the only backend. DATABASE_URL is ignored.
#
# sms_front

## Project requirements and development plan

See [Showroom CRM project requirements](docs/requirements/README.md) for the module specification, open business decisions, current implementation gaps and the proposed order of development. This is the planning baseline for extending the existing system one workflow at a time.


### Projects workflow (local implementation, 11 December 2026)

Projects now includes a full detail view, edit/save/cancel, phase history, status and employee assignment, role contacts and activity/outcome notes. The list and Project Reports share branch/status/type/phase/employee/creation-date/search filters with CSV/Excel exports. Imports validate every row before creating projects and display row errors. See [Project deployment checks](docs/requirements/DEPLOYMENT_CHECK_09.md) for validation and remaining scope. Deploy both backend and frontend; this update needs no new migration beyond existing project migrations.

### Work/site visits and SMS automation (11 December 2026)

[Change 10](docs/requirements/DEPLOYMENT_CHECK_10.md) adds linked tasks/site visits, project-issue reassignment, independent review, history, protected attachments, site-visit exports and persistent SMS rules/templates/schedules/history. Apply migrations through 0018 and deploy both applications. Install `deploy/sms-worker.service`/`.timer` to process scheduled messages without an open browser; new event rules default to disabled. Configure private `SMS_MEDIA_ROOT` storage and back it up separately from the database. No live SMS is sent by migrations or tests.

### Bulk SMS campaigns and queue management

[Change 12](docs/requirements/DEPLOYMENT_CHECK_12.md) adds selected/all-customer/all-employee audiences, branch filters, campaign snapshots, provider batching, queue pause/cancel/retry controls and scheduler health. Apply migration 0021 and rebuild the frontend. Development `runserver` supervises a sender; production uses the updated continuous `sms-worker.service` installed by `deploy/update.sh`. Restart an existing development server once. Configure the existing encrypted gateway token/sender and enable the desired automation rules.
