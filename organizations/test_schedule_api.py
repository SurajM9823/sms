import json
from datetime import date, timedelta
from django.test import TestCase, override_settings
from django.utils import timezone
from .models import Branch, Designation, Employee, Holiday, Organization, Role, User, WorkSchedule


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class ScheduleAndHolidayApiTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', first_name='Org', last_name='Owner')
        self.org = Organization.objects.create(owner=self.owner, name='Showroom Org')
        self.branch_a = Branch.objects.create(organization=self.org, name='Kathmandu', code='ktm')
        self.branch_b = Branch.objects.create(organization=self.org, name='Pokhara', code='pkr')

        self.admin_role = Role.objects.create(organization=self.org, name='Branch Admin', can_manage_users=True)
        self.emp_role = Role.objects.create(organization=self.org, name='Staff', can_manage_users=False)
        self.designation = Designation.objects.create(organization=self.org, name='Sales Executive')

        self.branch_a_admin = User.objects.create_user(
            username='admin_a', first_name='Admin', last_name='A',
            branch=self.branch_a, role=self.admin_role, is_organization_user=False,
        )
        self.emp_a_user = User.objects.create_user(
            username='emp_a', first_name='Emp', last_name='A',
            branch=self.branch_a, role=self.emp_role, is_organization_user=False,
        )
        self.emp_b_user = User.objects.create_user(
            username='emp_b', first_name='Emp', last_name='B',
            branch=self.branch_b, role=self.emp_role, is_organization_user=False,
        )
        self.emp_a = Employee.objects.create(
            user=self.emp_a_user, designation=self.designation,
            joined_on=date(2025, 1, 1), daily_report_required=True,
        )
        self.emp_b = Employee.objects.create(
            user=self.emp_b_user, designation=self.designation,
            joined_on=date(2025, 1, 1), daily_report_required=True,
        )

        # Separate tenant organization
        self.foreign_owner = User.objects.create_user(username='foreign_owner')
        self.foreign_org = Organization.objects.create(owner=self.foreign_owner, name='Foreign Org')
        self.foreign_branch = Branch.objects.create(organization=self.foreign_org, name='Foreign Branch', code='fb')

        self.client.force_login(self.owner)

    def req(self, method, path, data=None):
        url = f'/api/workspace/{path}/'
        if method == 'get':
            return self.client.get(url, data or {})
        return getattr(self.client, method)(
            url,
            json.dumps(data if data is not None else {}),
            content_type='application/json',
        )

    def test_organization_schedule_creation_and_effective_resolution(self):
        # Before any schedule exists
        initial = self.req('get', 'schedules/effective').json()
        self.assertEqual(initial['effective']['source'], 'default')
        self.assertEqual(initial['effective']['weekly_off_days'], [])
        self.assertFalse(initial['organization_schedule']['exists'])

        # Reject invalid/numeric weekday indices
        bad = self.req('patch', 'schedules', {'branch': None, 'weekly_off_days': [6]})
        self.assertEqual(bad.status_code, 400)

        # Create org default schedule with canonical weekday codes
        res = self.req('patch', 'schedules', {
            'branch': None,
            'weekly_off_days': ['sat', 'sun'],
            'daily_report_deadline_enabled': True,
            'daily_report_deadline_time': '17:30',
            'auto_birthday_sms_time': '08:45',
            'is_active': True,
        })
        self.assertEqual(res.status_code, 200, res.content)
        payload = res.json()
        self.assertEqual(payload['schedule']['scope'], 'organization')
        self.assertEqual(payload['schedule']['weekly_off_days'], ['sat', 'sun'])
        self.assertEqual(payload['schedule']['updated_by']['id'], self.owner.pk)

        # Branch A inherits org default
        eff_a = self.req('get', 'schedules/effective', {'branch': self.branch_a.pk}).json()
        self.assertEqual(eff_a['effective']['source'], 'organization')
        self.assertEqual(eff_a['effective']['weekly_off_days'], ['sat', 'sun'])
        self.assertIsNone(eff_a['branch_schedule'])

    def test_branch_schedule_override_and_deactivation_fallback(self):
        self.req('patch', 'schedules', {'branch': None, 'weekly_off_days': ['sat']})

        # Branch A overrides to Friday
        res = self.req('patch', 'schedules', {
            'branch': self.branch_a.pk,
            'weekly_off_days': ['fri'],
            'is_active': True,
        })
        self.assertEqual(res.status_code, 200, res.content)
        eff_a = self.req('get', 'schedules/effective', {'branch': self.branch_a.pk}).json()
        self.assertEqual(eff_a['effective']['source'], 'branch')
        self.assertEqual(eff_a['effective']['weekly_off_days'], ['fri'])

        # Branch B still inherits org default
        eff_b = self.req('get', 'schedules/effective', {'branch': self.branch_b.pk}).json()
        self.assertEqual(eff_b['effective']['source'], 'organization')
        self.assertEqual(eff_b['effective']['weekly_off_days'], ['sat'])

        # Deactivating Branch A override reverts effective schedule to org default
        self.req('patch', 'schedules', {'branch': self.branch_a.pk, 'is_active': False})
        eff_a_after = self.req('get', 'schedules/effective', {'branch': self.branch_a.pk}).json()
        self.assertEqual(eff_a_after['effective']['source'], 'organization')
        self.assertEqual(eff_a_after['effective']['weekly_off_days'], ['sat'])

    def test_org_and_branch_holidays_and_duplicate_prevention(self):
        # Org-wide holiday
        org_hol = self.req('post', 'holidays', {
            'branch': None,
            'date': '2026-10-20',
            'name': 'Dashain Tika',
        })
        self.assertEqual(org_hol.status_code, 201, org_hol.content)
        self.assertEqual(org_hol.json()['scope'], 'organization')

        # Duplicate org-wide holiday on same date rejected
        dup_org = self.req('post', 'holidays', {
            'branch': None,
            'date': '2026-10-20',
            'name': 'Duplicate Dashain',
        })
        self.assertEqual(dup_org.status_code, 400)

        # Branch-specific holiday on Branch A
        br_hol = self.req('post', 'holidays', {
            'branch': self.branch_a.pk,
            'date': '2026-11-05',
            'name': 'Kathmandu Jatra',
        })
        self.assertEqual(br_hol.status_code, 201, br_hol.content)
        self.assertEqual(br_hol.json()['scope'], 'branch')
        self.assertEqual(br_hol.json()['branch']['id'], self.branch_a.pk)

        # Duplicate branch holiday on same branch + date rejected
        dup_br = self.req('post', 'holidays', {
            'branch': self.branch_a.pk,
            'date': '2026-11-05',
            'name': 'Dup Jatra',
        })
        self.assertEqual(dup_br.status_code, 400)

        # Same date on Branch B is allowed
        br_b_hol = self.req('post', 'holidays', {
            'branch': self.branch_b.pk,
            'date': '2026-11-05',
            'name': 'Pokhara Festival',
        })
        self.assertEqual(br_b_hol.status_code, 201)

        # Edit and deactivate holiday
        hid = br_hol.json()['id']
        patched = self.req('patch', f'holidays/{hid}', {'name': 'Indra Jatra', 'is_active': False})
        self.assertEqual(patched.status_code, 200)
        self.assertEqual(patched.json()['name'], 'Indra Jatra')
        self.assertFalse(patched.json()['is_active'])

        # Delete holiday
        deleted = self.req('delete', f'holidays/{hid}')
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(Holiday.objects.filter(pk=hid).exists())

    def test_permissions_owner_branch_admin_employee_and_cross_org_isolation(self):
        org_hol = Holiday.objects.create(
            organization=self.org, branch=None, date=date(2026, 9, 1), name='Org Holiday', created_by=self.owner
        )
        br_b_hol = Holiday.objects.create(
            organization=self.org, branch=self.branch_b, date=date(2026, 9, 2), name='Branch B Holiday', created_by=self.owner
        )
        foreign_hol = Holiday.objects.create(
            organization=self.foreign_org, branch=None, date=date(2026, 9, 3), name='Foreign Holiday', created_by=self.foreign_owner
        )

        # Branch A admin permissions
        self.client.force_login(self.branch_a_admin)
        # Cannot modify org schedule
        self.assertEqual(self.req('patch', 'schedules', {'branch': None, 'weekly_off_days': ['sun']}).status_code, 403)
        # Cannot modify Branch B schedule
        self.assertEqual(self.req('patch', 'schedules', {'branch': self.branch_b.pk, 'weekly_off_days': ['sun']}).status_code, 403)
        # Can modify Branch A schedule
        self.assertEqual(self.req('patch', 'schedules', {'branch': self.branch_a.pk, 'weekly_off_days': ['fri']}).status_code, 200)

        # Cannot create org-wide holiday (branch=None or 'org')
        self.assertEqual(self.req('post', 'holidays', {'branch': None, 'date': '2026-09-10', 'name': 'Sneaky Org'}).status_code, 403)
        self.assertEqual(self.req('post', 'holidays', {'branch': 'org', 'date': '2026-09-10', 'name': 'Sneaky Org'}).status_code, 403)
        # Cannot create holiday on Branch B
        self.assertEqual(self.req('post', 'holidays', {'branch': self.branch_b.pk, 'date': '2026-09-10', 'name': 'Sneaky B'}).status_code, 403)
        # Can create holiday on own Branch A, and it stays branch-scoped
        own_hol = self.req('post', 'holidays', {'branch': self.branch_a.pk, 'date': '2026-09-10', 'name': 'Branch A Day'})
        self.assertEqual(own_hol.status_code, 201)
        self.assertEqual(own_hol.json()['branch']['id'], self.branch_a.pk)

        # Cannot edit/delete org-wide or Branch B or Foreign holiday
        self.assertEqual(self.req('patch', f'holidays/{org_hol.pk}', {'name': 'Tamper'}).status_code, 403)
        self.assertEqual(self.req('delete', f'holidays/{org_hol.pk}').status_code, 403)
        self.assertEqual(self.req('get', f'holidays/{br_b_hol.pk}').status_code, 404)
        self.assertEqual(self.req('get', f'holidays/{foreign_hol.pk}').status_code, 404)

        # Employee: read-only access
        self.client.force_login(self.emp_a_user)
        self.assertEqual(self.req('get', 'schedules/effective').status_code, 200)
        visible = self.req('get', 'holidays').json()
        visible_ids = {row['id'] for row in visible['results']}
        self.assertIn(org_hol.pk, visible_ids)
        self.assertIn(own_hol.json()['id'], visible_ids)
        self.assertNotIn(br_b_hol.pk, visible_ids)
        self.assertNotIn(foreign_hol.pk, visible_ids)
        self.assertEqual(self.req('patch', 'schedules', {'branch': self.branch_a.pk, 'weekly_off_days': []}).status_code, 403)
        self.assertEqual(self.req('post', 'holidays', {'branch': self.branch_a.pk, 'date': '2026-09-15', 'name': 'Blocked'}).status_code, 403)
        self.assertEqual(self.req('post', 'schedules/import-local', {'holidays': []}).status_code, 403)

        # Cross-organization owner isolation
        self.client.force_login(self.foreign_owner)
        self.assertEqual(self.req('get', f'holidays/{org_hol.pk}').status_code, 404)
        self.assertEqual(self.req('post', 'holidays', {'branch': self.branch_a.pk, 'date': '2026-09-20', 'name': 'Cross Org'}).status_code, 404)
        self.assertEqual(self.req('patch', 'schedules', {'branch': self.branch_a.pk, 'weekly_off_days': ['mon']}).status_code, 404)

    def test_missing_reports_excludes_weekly_offs_and_active_holidays(self):
        # 2026-12-11 is Friday, 2026-12-12 is Saturday, 2026-12-08 is Tuesday
        self.req('patch', 'schedules', {'branch': None, 'weekly_off_days': ['sat']})
        self.req('patch', 'schedules', {'branch': self.branch_b.pk, 'weekly_off_days': ['fri'], 'is_active': True})

        # On Saturday 2026-12-12: Branch A (org sat off) excluded, Branch B (fri off) included -> count 1 (emp_b)
        sat_missing = self.req('get', 'reports/missing', {'date': '2026-12-12'}).json()
        self.assertEqual(sat_missing['count'], 1)
        self.assertEqual(sat_missing['results'][0]['id'], self.emp_b.pk)

        # On Friday 2026-12-11: Branch B (fri off) excluded, Branch A included -> count 1 (emp_a)
        fri_missing = self.req('get', 'reports/missing', {'date': '2026-12-11'}).json()
        self.assertEqual(fri_missing['count'], 1)
        self.assertEqual(fri_missing['results'][0]['id'], self.emp_a.pk)

        # On Tuesday 2026-12-08: both working -> count 2
        tue_missing = self.req('get', 'reports/missing', {'date': '2026-12-08'}).json()
        self.assertEqual(tue_missing['count'], 2)

        # Add branch-specific active holiday on Tuesday 2026-12-08 for Branch A -> only Branch B missing
        hol_a = self.req('post', 'holidays', {'branch': self.branch_a.pk, 'date': '2026-12-08', 'name': 'Branch A Off'}).json()
        tue_branch_hol = self.req('get', 'reports/missing', {'date': '2026-12-08'}).json()
        self.assertEqual(tue_branch_hol['count'], 1)
        self.assertEqual(tue_branch_hol['results'][0]['id'], self.emp_b.pk)

        # Inactive holiday does NOT exclude
        self.req('patch', f'holidays/{hol_a["id"]}', {'is_active': False})
        self.assertEqual(self.req('get', 'reports/missing', {'date': '2026-12-08'}).json()['count'], 2)

        # Org-wide active holiday excludes all branches
        self.req('post', 'holidays', {'branch': None, 'date': '2026-12-08', 'name': 'National Day'})
        self.assertEqual(self.req('get', 'reports/missing', {'date': '2026-12-08'}).json()['count'], 0)

        # Dashboard operations today check excludes org-wide holiday on today
        today = timezone.localdate()
        self.req('post', 'holidays', {'branch': None, 'date': today.isoformat(), 'name': 'Today Holiday'})
        ops = self.req('get', 'dashboard', {'section': 'operations'}).json()
        self.assertEqual(ops['counts']['Missing required reports'], 0)
        self.assertEqual(ops['missing'], [])

    def test_import_local_does_not_overwrite_existing_server_records(self):
        # Pre-existing server schedule and holiday
        WorkSchedule.objects.create(organization=self.org, branch=None, weekly_off_days=['sat'], updated_by=self.owner)
        Holiday.objects.create(organization=self.org, branch=None, date=date(2026, 10, 15), name='Server Holiday', created_by=self.owner)

        res = self.req('post', 'schedules/import-local', {
            'schedule': {'weekly_off_days': ['sun'], 'daily_report_deadline_enabled': False},
            'holidays': [
                {'date': '2026-10-15', 'name': 'Stale Local Holiday'},
                {'date': '2026-10-16', 'name': 'New Local Holiday'},
            ],
        })
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertFalse(body['schedule_imported'])
        self.assertTrue(body['schedule_skipped'])
        self.assertEqual(body['imported_holidays'], 1)
        self.assertEqual(body['skipped_holidays'], 1)

        # Existing records preserved untouched
        self.assertEqual(WorkSchedule.objects.get(organization=self.org, branch__isnull=True).weekly_off_days, ['sat'])
        self.assertEqual(Holiday.objects.get(organization=self.org, branch__isnull=True, date=date(2026, 10, 15)).name, 'Server Holiday')
        self.assertTrue(Holiday.objects.filter(organization=self.org, branch__isnull=True, date=date(2026, 10, 16), name='New Local Holiday').exists())
