# Branch and employee workspace API

Base URL: `https://sms.startupghar.com/api/workspace/`. All routes end in `/`. Use Django session cookies (`credentials: include`). Before POST, PATCH or DELETE, get a fresh CSRF token from `/api/auth/csrf/` and send `X-CSRFToken`. Request/response bodies are JSON, except explicitly requested exports.

## Access

The organization owner is the user linked by `Organization.owner` with organization access enabled. A role name such as "Admin" never grants organization ownership. The owner can manage branches and employees throughout that organization. A branch administrator is a user assigned to a branch with a role belonging to that organization and `can_manage_users=True`; they can manage employees in their own branch only. Other branch users can read their own branch's directories and submit/edit/delete their own work reports. They cannot create employees or branches. No user can query another organization through this API.

All querysets, record lookups, exports and print views use this scope. A foreign record ID returns 404. Unauthorized actions return 403, missing sessions 401, validation failures 400, and conflicting concurrent writes 409. Validation errors contain `{ "error": "...", "fields": { "field": ["message"] } }`. Inactive branches prevent branch-user sessions from being restored and prevent API access; their data remains visible to the owner.

## Endpoints

| Method | Relative route | Purpose |
| --- | --- | --- |
| GET | `bootstrap/` | Scoped branch/employee selector options, saved roles/designations and server permissions |
| GET, POST | `branches/` | List branches; owner-only creation, optionally with administrator account |
| GET, PATCH | `branches/<id>/` | Scoped details; owner-only editing/status changes |
| POST | `branches/<id>/admins/` | Owner-only administrator account creation |
| GET, POST | `employees/` | Scoped list; owner/branch-admin creation with mandatory user account |
| GET, PATCH | `employees/<id>/` | Scoped details; owner/branch-admin profile/account updates |
| GET | `available-users/` | Unlinked users available to employee managers; excludes owners and Django staff/superusers |
| GET, POST | `lookups/roles/` | Saved organization roles; managers may create roles, only owners may grant branch-management permission |
| GET, POST | `lookups/designations/` | Saved organization designations; managers may create names |
| GET, POST | `reports/daily/` | Scoped daily submissions; one per employee/branch/date |
| GET, POST | `reports/field/` | Scoped field-work submissions |
| PATCH, DELETE | `reports/daily/<id>/`, `reports/field/<id>/` | Managers within scope, or the report's employee; employee identity cannot be changed |
| GET | `reports/missing/` | Required daily submissions missing on a selected calendar date |

The bootstrap `permissions` keys are `manage_branches`, `manage_employees`, and `view_all_branches`. Empty scopes do not receive global access. An account without an owned organization or assigned branch receives 403.

## Lists, filters, exports and printing

Lists return `{ results: [...], count, page, page_size, total_pages }`. Pagination uses `page=1`, `page_size=15` by default, with a maximum of 100. Ordering includes the record ID for stable pages. Out-of-range pages clamp to the last page.

- Branch filters: `search` (name/code/address/phone/email/manager/admin), `status=Active|Inactive|all`, optional `branch=<id>`.
- Employee filters: `search` (name, username, email, code, phone, designation, department), `branch=<id>|all`, `status=Active|Inactive|all`, `required=true|false|all`, `designation=<id>|all`, `department=<text>`, `from=YYYY-MM-DD`, `to=YYYY-MM-DD` (joining dates), `month=1..12` (birthdays), `birthday=true` (known birth dates only).
- Daily/field report filters: `search`, `branch=<id>|all`, `employee=<id>|all`, `from`, `to` (report dates).
- Missing daily-report filters: `date=YYYY-MM-DD` (default today in the Django timezone), `branch`, `employee`. Includes active employees requiring a report, joined by that date, with no submission. This uses calendar days; organization holiday exceptions are not yet configured.

Add `format=xlsx`, `format=csv` or `format=print` to any list route. Exports include ALL matching rows, independent of pagination, under the same scope. XLSX is a real workbook with safe inline-text cells. CSV uses UTF-8 BOM and neutralizes formula-like values. Print returns escaped HTML suitable for the browser's Print / Save as PDF dialog.

## Branch creation

```json
{
  "name": "New campus",
  "code": "new-campus",
  "email": "",
  "phone": "9800000000",
  "address": "Kathmandu",
  "manager_name": "",
  "status": "Active",
  "admin": {
    "username": "campus-admin",
    "first_name": "Ram",
    "last_name": "Sharma",
    "email": "ram@example.com",
    "password1": "choose-a-strong-password",
    "password2": "choose-a-strong-password"
  }
}
```

`admin` is optional. Branch and account creation are atomic. Codes are unique per organization. Django password validation and global username uniqueness apply. Created branch administrators are not organization owners, Django staff, or superusers. They are not employees unless an employee profile is subsequently linked to their account.

## Employee creation

```json
{
  "branch": 1,
  "role": 2,
  "designation": 3,
  "first_name": "Sita",
  "last_name": "Sharma",
  "email": "sita@example.com",
  "username": "sita",
  "password1": "choose-a-strong-password",
  "password2": "choose-a-strong-password",
  "employee_code": "EMP-001",
  "phone": "9800000000",
  "department": "Teaching",
  "joined_on": "2026-12-08",
  "date_of_birth": "1995-02-10",
  "daily_report_required": true,
  "address": "Kathmandu",
  "status": "Active"
}
```

Every employee has a required one-to-one user account, and the employee's branch is the user's required branch in this API. Branch, role and designation must belong to the caller's permitted organization/scope. Creation automatically creates the account when `existing_user` is omitted. To link an unlinked user instead, supply `existing_user=<id>`; username/password fields are not needed and the account must already belong to the selected branch. Profiles and users commit together or roll back together. Submitted `is_staff`, `is_superuser`, and ownership fields cannot grant privileges.

PATCH supports partial profile updates, branch transfer by the owner within the organization, role changes, and status. Status updates synchronize `User.is_active`. Username and password changes are not supported through profile PATCH. Birth dates cannot be in the future. Nonblank employee codes must be unique within a branch. Django staff/superuser accounts are not managed through this employee editor.

## Reports

Daily payload: `{ "employee": 1, "date": "2026-12-08", "work_completed": "...", "work_pending": "...", "remarks": "..." }`.

Field payload: `{ "employee": 1, "date": "2026-12-08", "customer_or_org": "...", "location": "...", "purpose": "...", "work_details": "...", "outcome": "...", "next_follow_up": "2026-12-10" }`.

Managers choose an employee within scope. Other users can submit only for their own linked employee profile. Report ownership cannot be transferred by PATCH. Birthday directories do not send SMS; SMS delivery remains outside this API.

## Deployment

Deploy backend first using the existing `deploy/update.sh` process, which backs up the production database, applies migrations `0003` and `0004`, collects static assets and restarts Django. Do not copy a development database onto the server. Then rebuild/redeploy the frontend from `sms_font` (`npm ci`, `npm run build`) and publish `dist/` contents to the active frontend web root. Existing users, roles, branches and employee profiles are preserved; new fields receive defaults. Earlier browser-local demo records are not automatically imported into Django.

Employee transfers do not move report history: reports retain the branch recorded at submission. A destination branch cannot read reports from the employee's previous branch.

## Customer directory

Apply migrations before running the updated frontend (`python manage.py migrate`).

- `GET/POST /api/workspace/customers/`: paginated directory and customer creation.
- `GET/PATCH /api/workspace/customers/<id>/`: view or edit a scoped customer. Set `status` to `Inactive` to archive; permanent deletion is not exposed.
- Filters: `search`, `branch`, `status`, `customer_type`, `page`, `page_size` (maximum 100).
- Required: `name`, `mobile`, `branch`. Optional: `company`, `email`, `address`, `delivery_address`, `notes`. Customer types: Homeowner (default), Contractor, Architect, Business. Status defaults to Active.
- Mobile accepts 10 Nepal digits starting 97/98 and common +977/977/00977 formatting. The canonical 10-digit value is unique per organization across every branch, enforced by a database constraint as well as form validation. Record IDs remain stable when a mobile number changes.
- Session ownership determines organization; users can access and assign customers only within their permitted branches. Existing workspace policy permits authenticated branch users to maintain their branch's customers.
- Only active customers are loaded into the existing SMS audience and sales picker. Sales quick-add uses this same customer endpoint. The directory does not send SMS on save. Existing sales and campaign workflows otherwise retain their current behavior.
- Validation failures return `error` and field-specific `fields`. The form retains entered values and displays the returned errors. Successful saves display confirmation.

Field scope: contact identity and company support homeowner/trade relationships; email supports alternative contact; separate contact/billing and delivery/site addresses support building-material deliveries. This follows the contact/address pattern documented by Odoo: https://www.odoo.com/documentation/18.0/applications/sales/sales_quotations/different_addresses.html . Notes support delivery instructions without inventing rigid business fields. HR personal information, inventory, accounting, credit limits and project-management modules are outside this customer directory.

The previous browser-only customer records are not automatically imported: they are untrusted per-browser demo data and may contain duplicate mobile identities. Re-enter verified customers through the directory.
