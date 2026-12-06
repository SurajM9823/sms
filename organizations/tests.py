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
