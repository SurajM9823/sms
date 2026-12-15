import json
from django.test import Client, TestCase
from .models import User, Organization, Branch, Role, Designation, Employee


class SessionApiTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='test-password-9724')
        self.org = Organization.objects.create(owner=self.owner, name='School')
        self.branch = Branch.objects.create(organization=self.org, name='Campus', code='campus')
        self.role = Role.objects.create(organization=self.org, name='Custom role')
        self.user = User.objects.create_user(username='employee', password='test-password-9724', branch=self.branch, role=self.role, is_organization_user=False)
        designation = Designation.objects.create(organization=self.org, name='Teacher')
        Employee.objects.create(user=self.user, designation=designation)
        self.client = Client(enforce_csrf_checks=True)

    def token(self):
        return self.client.get('/api/auth/csrf/').json()['csrfToken']

    def login(self, username='employee', password='test-password-9724'):
        return self.client.post('/api/auth/login/', json.dumps({'username': username, 'password': password}), content_type='application/json', HTTP_X_CSRFTOKEN=self.token())

    def test_full_session_and_logout(self):
        self.assertEqual(self.client.get('/api/auth/me/').status_code, 401)
        response = self.login()
        self.assertEqual(response.status_code, 200)
        user = response.json()['user']
        self.assertEqual(user['role']['name'], 'Custom role')
        self.assertEqual(user['branch']['id'], self.branch.pk)
        self.assertEqual(user['employee']['designation']['name'], 'Teacher')
        self.assertNotIn('password', user)
        self.assertTrue(response.cookies['sessionid']['httponly'])
        self.assertEqual(self.client.get('/api/auth/me/').json()['user'], user)
        self.assertIn('no-store', response['Cache-Control'])
        token = self.token()
        self.assertEqual(self.client.post('/api/auth/logout/', HTTP_X_CSRFTOKEN=token).status_code, 204)
        self.assertEqual(self.client.get('/api/auth/me/').status_code, 401)

    def test_invalid_inactive_and_csrf(self):
        self.assertEqual(self.login(password='wrong').status_code, 401)
        self.user.is_active = False
        self.user.save()
        self.assertEqual(self.login().status_code, 401)
        response = self.client.post('/api/auth/login/', '{}', content_type='application/json')
        self.assertEqual(response.status_code, 403)
        self.assertIn('error', response.json())
        self.assertEqual(self.client.get('/api/auth/login/').status_code, 405)

    def test_owner_nullable_profile_and_bad_json(self):
        user = self.login(username='owner').json()['user']
        self.assertEqual(user['user_type'], 'organization_owner')
        self.assertIsNone(user['branch'])
        self.assertIsNone(user['employee'])
        self.assertIsNone(user['role'])
        response = self.client.post('/api/auth/login/', '[]', content_type='application/json', HTTP_X_CSRFTOKEN=self.token())
        self.assertEqual(response.status_code, 400)

    def test_session_rejects_inactive_user_and_foreign_branch_input(self):
        self.login()
        response = self.client.get('/api/auth/me/?branch=999')
        self.assertEqual(response.json()['user']['branch']['id'], self.branch.pk)
        self.user.is_active = False
        self.user.save()
        self.assertEqual(self.client.get('/api/auth/me/').status_code, 401)

    def test_lowercase_active_branch_status_allows_login_and_rejects_inactive(self):
        self.branch.status = 'active'
        self.branch.save(update_fields=['status'])
        resp = self.login()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['user']['username'], 'employee')
        self.assertEqual(self.client.get('/api/auth/me/').status_code, 200)

        self.branch.status = 'Inactive'
        self.branch.save(update_fields=['status'])
        self.assertEqual(self.client.get('/api/auth/me/').status_code, 401)
        self.assertEqual(self.login().status_code, 401)
