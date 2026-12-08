import json
from datetime import date
from io import BytesIO
from zipfile import ZipFile
from xml.etree import ElementTree
from django.test import TestCase, Client, override_settings
from .models import User, Organization, Branch, Role, Designation, Employee, DailyReport, FieldReport


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class WorkspaceApiTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner')
        self.org = Organization.objects.create(owner=self.owner, name='Our organization')
        self.a = Branch.objects.create(organization=self.org, name='Alpha', code='alpha')
        self.b = Branch.objects.create(organization=self.org, name='Beta', code='beta')
        other = User.objects.create_user(username='other-owner')
        self.foreign_org = Organization.objects.create(owner=other, name='Foreign organization')
        self.foreign = Branch.objects.create(organization=self.foreign_org, name='Secret foreign branch', code='secret')
        self.manager_role = Role.objects.create(organization=self.org, name='Custom manager', can_manage_users=True)
        self.role = Role.objects.create(organization=self.org, name='Employee')
        self.designation = Designation.objects.create(organization=self.org, name='Teacher')
        self.manager = User.objects.create_user(username='manager', branch=self.a, role=self.manager_role, is_organization_user=False)
        self.regular = User.objects.create_user(username='regular', first_name='Regular', branch=self.a, role=self.role, is_organization_user=False)
        self.peer = User.objects.create_user(username='peer', first_name='Peer', branch=self.a, role=self.role, is_organization_user=False)
        self.beta_user = User.objects.create_user(username='beta-user', first_name='Beta employee', branch=self.b, role=self.role, is_organization_user=False)
        self.employee = Employee.objects.create(user=self.regular, designation=self.designation, employee_code='A1', joined_on=date(2020, 1, 1), date_of_birth=date(1995, 2, 10))
        self.peer_employee = Employee.objects.create(user=self.peer, designation=self.designation, employee_code='A2')
        self.beta_employee = Employee.objects.create(user=self.beta_user, designation=self.designation, employee_code='B1')
        foreign_role = Role.objects.create(organization=self.foreign_org, name='Foreign role')
        self.foreign_designation = Designation.objects.create(organization=self.foreign_org, name='Foreign designation')
        foreign_user = User.objects.create_user(username='foreign-user', first_name='Secret employee', branch=self.foreign, role=foreign_role, is_organization_user=False)
        self.foreign_employee = Employee.objects.create(user=foreign_user, designation=self.foreign_designation)
        self.client.force_login(self.owner)

    def post(self, path, data, method='post'):
        return getattr(self.client, method)('/api/workspace/' + path + '/', json.dumps(data), content_type='application/json')

    def get(self, path, **params):
        return self.client.get('/api/workspace/' + path + '/', params)

    def profile(self, **updates):
        data = {'branch': self.a.pk, 'role': self.role.pk, 'designation': self.designation.pk,
                'first_name': 'New', 'last_name': 'Employee', 'email': 'new@example.com',
                'username': 'new-user', 'password1': 'Strong-password-8924', 'password2': 'Strong-password-8924',
                'employee_code': 'NEW1', 'phone': '9800000000', 'department': 'Teaching', 'joined_on': '2026-01-01',
                'date_of_birth': '1995-03-04', 'daily_report_required': True, 'status': 'Active'}
        data.update(updates)
        return data

    def test_session_and_csrf_are_required(self):
        self.client.logout()
        self.assertEqual(self.get('branches').status_code, 401)
        self.assertEqual(self.get('employees').status_code, 401)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        response = client.post('/api/workspace/branches/', '{}', content_type='application/json')
        self.assertEqual(response.status_code, 403)
        self.assertIn('error', response.json())

    def test_owner_and_branch_user_scope_including_exports_and_detail(self):
        self.assertEqual(self.get('branches').json()['count'], 2)
        self.assertEqual(self.get('employees').json()['count'], 3)
        self.assertEqual(self.get(f'branches/{self.foreign.pk}').status_code, 404)
        self.client.force_login(self.manager)
        self.assertEqual(self.get('branches').json()['count'], 1)
        self.assertEqual(self.get('employees').json()['count'], 2)
        self.assertEqual(self.get('employees', branch=self.b.pk).json()['count'], 0)
        self.assertEqual(self.get(f'branches/{self.b.pk}').status_code, 404)
        self.assertEqual(self.get(f'employees/{self.beta_employee.pk}').status_code, 404)
        self.assertEqual(self.post(f'employees/{self.beta_employee.pk}', {'status': 'Inactive'}, 'patch').status_code, 404)
        for mode in ['csv', 'xlsx', 'print']:
            response = self.get('employees', format=mode)
            self.assertEqual(response.status_code, 200)
            if mode != 'xlsx':
                self.assertNotContains(response, 'Beta employee')
                self.assertNotContains(response, 'Secret employee')
            else:
                with ZipFile(BytesIO(response.content)) as archive:
                    sheet = archive.read('xl/worksheets/sheet1.xml')
                    ElementTree.fromstring(sheet)
                    self.assertNotIn(b'Beta employee', sheet)
                    self.assertNotIn(b'Secret employee', sheet)

    def test_only_owner_can_create_edit_and_assign_branch_admin(self):
        self.client.force_login(self.manager)
        payload = {'name': 'Unauthorized', 'code': 'blocked', 'status': 'Active'}
        self.assertEqual(self.post('branches', payload).status_code, 403)
        self.assertEqual(self.post(f'branches/{self.a.pk}', {'name': 'Hijacked'}, 'patch').status_code, 403)
        self.assertEqual(self.post(f'branches/{self.a.pk}/admins', self.profile()).status_code, 403)
        self.assertFalse(self.get('bootstrap').json()['permissions']['manage_branches'])
        self.client.force_login(self.owner)
        payload.update(name='Gamma', code='gamma', admin=self.profile())
        response = self.post('branches', payload)
        self.assertEqual(response.status_code, 201, response.content)
        account = User.objects.get(username='new-user')
        self.assertEqual(account.branch_id, response.json()['id'])
        self.assertTrue(account.role.can_manage_users)
        self.assertTrue(account.check_password('Strong-password-8924'))
        self.assertFalse(account.is_staff)
        self.assertFalse(account.is_organization_user)

    def test_branch_admin_account_failure_rolls_back_branch_and_roles(self):
        response = self.post('branches', {'name': 'Rollback', 'code': 'rollback', 'status': 'Active', 'admin': {'username': 'owner', 'password1': 'Strong-password-8924', 'password2': 'Strong-password-8924'}})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Branch.objects.filter(code='rollback').exists())

    def test_create_employee_automatically_creates_real_user(self):
        self.client.force_login(self.manager)
        response = self.post('employees', self.profile(is_staff=True, is_superuser=True, is_organization_user=True))
        self.assertEqual(response.status_code, 201, response.content)
        employee = Employee.objects.get(pk=response.json()['id'])
        self.assertEqual(employee.user.branch, self.a)
        self.assertTrue(employee.user.check_password('Strong-password-8924'))
        self.assertFalse(employee.user.is_staff)
        self.assertFalse(employee.user.is_superuser)
        self.assertFalse(employee.user.is_organization_user)
        self.assertTrue(self.client.login(username='new-user', password='Strong-password-8924'))

    def test_employee_creation_rejects_foreign_branch_role_and_designation_atomically(self):
        self.client.force_login(self.manager)
        foreign_role = Role.objects.get(organization=self.foreign_org)
        for patch in [{'branch': self.b.pk}, {'branch': self.foreign.pk}, {'role': foreign_role.pk}, {'designation': self.foreign_designation.pk}, {'password2': 'mismatch'}, {'date_of_birth': '2999-01-01'}]:
            response = self.post('employees', self.profile(**patch))
            self.assertEqual(response.status_code, 400, response.content)
            self.assertFalse(User.objects.filter(username='new-user').exists())
        self.client.force_login(self.regular)
        self.assertEqual(self.post('employees', self.profile()).status_code, 403)
        self.assertEqual(self.post(f'employees/{self.employee.pk}', {'phone': 'blocked'}, 'patch').status_code, 403)

    def test_link_existing_account_and_update_status(self):
        self.client.force_login(self.manager)
        before = User.objects.count()
        response = self.post('employees', self.profile(existing_user=self.manager.pk, username='', password1='', password2=''))
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(User.objects.count(), before)
        self.assertEqual(Employee.objects.get(pk=response.json()['id']).user_id, self.manager.pk)
        self.client.force_login(self.owner)
        response = self.post(f'employees/{self.employee.pk}', {'status': 'Inactive', 'phone': '9811111111'}, 'patch')
        self.assertEqual(response.status_code, 200, response.content)
        self.regular.refresh_from_db()
        self.assertFalse(self.regular.is_active)
        self.assertEqual(self.get('employees', status='Inactive').json()['count'], 1)

    def test_cannot_link_owner_or_foreign_user_and_codes_are_unique_per_branch(self):
        self.client.force_login(self.manager)
        for user in [self.owner, self.beta_user]:
            response = self.post('employees', self.profile(existing_user=user.pk))
            self.assertEqual(response.status_code, 404)
        response = self.post('employees', self.profile(employee_code='A1'))
        self.assertEqual(response.status_code, 400)
        self.assertFalse(User.objects.filter(username='new-user').exists())

    def test_branch_status_restricts_sessions(self):
        response = self.post(f'branches/{self.a.pk}', {'status': 'Inactive'}, 'patch')
        self.assertEqual(response.status_code, 200)
        self.client.force_login(self.manager)
        self.assertEqual(self.get('bootstrap').status_code, 403)
        self.assertEqual(self.client.get('/api/auth/me/').status_code, 401)
        self.client.force_login(self.owner)
        self.assertEqual(self.get('branches', status='Inactive').json()['count'], 1)

    def test_filters_and_stable_server_pagination(self):
        admin_search = self.get('branches', search='manager').json()
        self.assertEqual(admin_search['count'], 1)
        self.assertEqual(admin_search['results'][0]['employee_count'], 2)
        self.assertEqual(self.get('employees', search='Regular', month=2).json()['count'], 1)
        self.assertEqual(self.get('employees', **{'from': '2021-01-01'}).json()['count'], 0)
        self.assertEqual(self.get('employees', **{'from': '2027-01-01', 'to': '2026-01-01'}).status_code, 400)
        self.assertEqual(self.get('employees', required='nonsense').status_code, 400)
        for i in range(20):
            Branch.objects.create(organization=self.org, name=f'Extra {i:02}', code=f'extra-{i}')
        first = self.get('branches', search='Extra', page_size=15).json()
        second = self.get('branches', search='Extra', page_size=15, page=2).json()
        self.assertEqual(first['count'], 20)
        self.assertEqual(len(first['results']), 15)
        self.assertEqual(len(second['results']), 5)
        self.assertFalse({row['id'] for row in first['results']} & {row['id'] for row in second['results']})
        self.assertEqual(self.get('branches', page_size=101).status_code, 400)
        self.assertEqual(self.get('branches', format='print', search='Extra', page=2).content.count(b'<tr>'), 21)

    def test_lookup_names_are_scoped_and_admin_access_requires_owner(self):
        self.client.force_login(self.manager)
        a = self.post('lookups/designations', {'name': 'Coordinator'}).json()
        b = self.post('lookups/designations', {'name': ' coordinator '}).json()
        self.assertEqual(a['id'], b['id'])
        self.assertEqual(self.post('lookups/roles', {'name': 'Forged admin', 'can_manage_users': True}).status_code, 403)
        self.assertNotContains(self.get('lookups/designations'), 'Foreign designation')
        self.client.force_login(self.regular)
        self.assertEqual(self.post('lookups/designations', {'name': 'Blocked'}).status_code, 403)

    def test_reports_persist_and_cannot_cross_branch_or_impersonate_peers(self):
        self.client.force_login(self.regular)
        data = {'employee': self.employee.pk, 'date': '2026-12-08', 'work_completed': 'Real completed work'}
        response = self.post('reports/daily', data)
        self.assertEqual(response.status_code, 201, response.content)
        report_id = response.json()['id']
        self.assertEqual(self.post('reports/daily', data).status_code, 400)
        data['employee'] = self.peer_employee.pk
        self.assertEqual(self.post('reports/daily', data).status_code, 400)
        self.assertEqual(self.post(f'reports/daily/{report_id}', {'work_pending': 'Pending'}, 'patch').status_code, 200)
        self.client.force_login(self.peer)
        self.assertEqual(self.post(f'reports/daily/{report_id}', {'work_pending': 'Hijack'}, 'patch').status_code, 403)
        self.client.force_login(self.beta_user)
        self.assertEqual(self.get('reports/daily').json()['count'], 0)
        self.assertEqual(self.post(f'reports/daily/{report_id}', {}, 'delete').status_code, 404)
        self.assertNotContains(self.get('reports/daily', format='print'), 'Real completed work')

    def test_field_reports_and_missing_required_reports(self):
        self.client.force_login(self.manager)
        data = {'employee': self.employee.pk, 'date': '2026-12-08', 'customer_or_org': 'School visit', 'location': 'Campus', 'purpose': 'Inspection', 'work_details': 'Inspected classrooms'}
        response = self.post('reports/field', data)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self.get('reports/field', search='School visit').json()['count'], 1)
        missing = self.get('reports/missing', date='2026-12-08').json()
        self.assertEqual(missing['count'], 2)
        self.post('reports/daily', {'employee': self.employee.pk, 'date': '2026-12-08', 'work_completed': 'Done'})
        self.assertEqual(self.get('reports/missing', date='2026-12-08').json()['count'], 1)
        self.assertEqual(self.post(f'reports/field/{response.json()["id"]}', {}, 'delete').status_code, 200)
        self.assertFalse(FieldReport.objects.exists())

    def test_print_escapes_markup_and_csv_avoids_spreadsheet_formulas(self):
        self.employee.department = '<script>alert(1)</script>'
        self.employee.user.first_name = '=HYPERLINK("bad")'
        self.employee.user.save()
        self.employee.save()
        response = self.get('employees', format='print')
        self.assertContains(response, '&lt;script&gt;')
        self.assertNotContains(response, '<script>')
        self.assertContains(self.get('employees', format='csv'), "'=HYPERLINK")


    def test_employee_transfer_never_exposes_source_branch_report_history(self):
        self.client.force_login(self.regular)
        payload = {'employee': self.employee.pk, 'date': '2026-12-08', 'work_completed': 'Source branch work'}
        self.assertEqual(self.post('reports/daily', payload).status_code, 201)
        self.client.force_login(self.owner)
        response = self.post(f'employees/{self.employee.pk}', {'branch': self.b.pk}, 'patch')
        self.assertEqual(response.status_code, 200, response.content)
        self.client.force_login(self.manager)
        records = self.get('reports/daily').json()
        self.assertEqual(records['count'], 1)
        self.assertEqual(records['results'][0]['branch_id'], self.a.pk)
        self.client.force_login(self.beta_user)
        self.assertEqual(self.get('reports/daily').json()['count'], 0)
        self.assertNotContains(self.get('reports/daily', format='print'), 'Source branch work')
        self.assertEqual(self.get('reports/missing', date='2026-12-08').json()['count'], 2)
        self.client.force_login(self.regular)
        payload['work_completed'] = 'Destination branch work'
        self.assertEqual(self.post('reports/daily', payload).status_code, 201)
        self.assertEqual(DailyReport.objects.count(), 2)

    def test_employee_manager_cannot_modify_django_staff_accounts(self):
        self.regular.is_staff = True
        self.regular.save()
        for user in [self.manager, self.owner]:
            self.client.force_login(user)
            self.assertEqual(self.post(f'employees/{self.employee.pk}', {'email': 'blocked@example.com'}, 'patch').status_code, 403)
