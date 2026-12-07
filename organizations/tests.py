from django.test import TestCase
from django.urls import reverse
from .models import User, Organization, Branch

class OrganizationFlowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='owner', password='test-password-9284')
        self.other = User.objects.create_user(username='other', password='test-password-9284')
    def test_login_required(self):
        for url in ['dashboard', 'organization_edit', 'branch_create']:
            self.assertRedirects(self.client.get(reverse(url)), reverse('login') + '?next=' + reverse(url))
    def test_full_flow_and_ownership(self):
        self.client.force_login(self.user)
        self.assertContains(self.client.get('/api/'), 'Create organization')
        self.client.post(reverse('organization_edit'), {'name': 'My School', 'owner': self.other.pk})
        org = Organization.objects.get()
        self.assertEqual(org.owner, self.user)
        self.client.post(reverse('branch_create'), {'name': 'Main campus', 'code': 'main'})
        self.assertEqual(Branch.objects.get().organization, org)
        self.assertContains(self.client.get('/api/'), 'Main campus')
        response = self.client.post(reverse('branch_create'), {'name': 'Duplicate', 'code': 'main'})
        self.assertContains(response, 'already used')
        self.assertEqual(Branch.objects.count(), 1)
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get('/api/'), 'Main campus')
        self.client.post(reverse('organization_edit'), {'name': 'Other school'})
        self.client.post(reverse('branch_create'), {'name': 'Other campus', 'code': 'main'})
        self.assertEqual(Branch.objects.count(), 2)
        self.assertEqual(Organization.objects.get(owner=self.user).name, 'My School')
    def test_branch_requires_organization_and_admin_is_restricted(self):
        self.client.force_login(self.user)
        self.assertRedirects(self.client.get(reverse('branch_create')), reverse('organization_edit'))
        self.assertEqual(self.client.get('/api/admin/').status_code, 302)
    def test_disabled_role_and_inactive_login(self):
        self.user.is_organization_user = False
        self.user.save()
        self.client.force_login(self.user)
        self.assertEqual(self.client.get('/api/').status_code, 403)
        self.client.logout()
        self.user.is_active = False
        self.user.save()
        self.assertFalse(self.client.login(username='owner', password='test-password-9284'))
    def test_csrf_required(self):
        from django.test import Client
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(client.post(reverse('organization_edit'), {'name': 'Blocked'}).status_code, 403)


class BranchUserTests(TestCase):
    def setUp(self):
        from .models import Role, Designation
        self.owner = User.objects.create_user(username='owner')
        self.org = Organization.objects.create(owner=self.owner, name='School')
        self.branch = Branch.objects.create(organization=self.org, name='Main', code='main')
        self.role = Role.objects.create(organization=self.org, name='Teacher')
        self.designation = Designation.objects.create(organization=self.org, name='Senior teacher')
        self.client.force_login(self.owner)
        self.url = reverse('branch_user_create', args=[self.branch.pk])
        self.data = {'username': 'teacher', 'password1': 'safe-password-78263', 'password2': 'safe-password-78263', 'role': self.role.pk}

    def test_optional_employee_and_password(self):
        from .models import Employee
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(username='teacher')
        self.assertTrue(user.check_password(self.data['password1']))
        self.assertEqual(user.branch, self.branch)
        self.assertFalse(user.is_staff)
        self.assertFalse(Employee.objects.exists())
        self.data.update(username='employee', is_employee='on', designation=self.designation.pk)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 302)
        self.assertEqual(Employee.objects.get().user.username, 'employee')

    def test_invalid_employee_does_not_create_user(self):
        self.data['is_employee'] = 'on'
        self.assertContains(self.client.post(self.url, self.data), 'Select a designation')
        self.assertFalse(User.objects.filter(username='teacher').exists())

    def test_tenant_isolation_and_lookup_duplicates(self):
        from .models import Role
        other = User.objects.create_user(username='other')
        org = Organization.objects.create(owner=other, name='Other')
        foreign_role = Role.objects.create(organization=org, name='Foreign')
        self.data['role'] = foreign_role.pk
        self.assertEqual(self.client.post(self.url, self.data).status_code, 200)
        self.assertFalse(User.objects.filter(username='teacher').exists())
        lookup = reverse('lookup_create', args=[self.branch.pk, 'roles'])
        a = self.client.post(lookup, {'name': 'Librarian'}).json()
        b = self.client.post(lookup, {'name': ' librarian '}).json()
        self.assertEqual(a['id'], b['id'])
        self.client.force_login(other)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(lookup, {'name': 'Blocked'}).status_code, 403)

    def test_manager_access_and_employee_login(self):
        from .models import Role
        admin_role = Role.objects.create(organization=self.org, name='Admin', can_manage_users=True)
        manager = User.objects.create_user(username='manager', branch=self.branch, role=admin_role, is_organization_user=False)
        self.client.force_login(manager)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        lookup = reverse('lookup_create', args=[self.branch.pk, 'roles'])
        self.assertEqual(self.client.post(lookup, {'name': 'New admin', 'can_manage_users': 'true'}).status_code, 403)
        employee = User.objects.create_user(username='regular', branch=self.branch, role=self.role, is_organization_user=False)
        self.client.force_login(employee)
        self.assertRedirects(self.client.get(reverse('dashboard')), reverse('branch_detail', args=[self.branch.pk]))
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_form_renders(self):
        self.assertContains(self.client.get(self.url), 'Create employee profile')
        self.assertContains(self.client.get(reverse('branch_detail', args=[self.branch.pk])), 'Create user')
