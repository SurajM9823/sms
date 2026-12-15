import json
from io import BytesIO
from uuid import uuid4
from unittest.mock import patch, MagicMock
from urllib.error import HTTPError, URLError
from django.test import TestCase, SimpleTestCase, override_settings
from .models import User, Organization, Branch, Role, SmsGateway, SmsTestAttempt
from . import sparrow


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class SmsSettingsTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner')
        self.org = Organization.objects.create(owner=self.owner, name='School')
        branch = Branch.objects.create(organization=self.org, name='Main', code='main')
        role = Role.objects.create(organization=self.org, name='Branch Admin', can_manage_users=True)
        self.manager = User.objects.create_user(username='manager', branch=branch, role=role, is_organization_user=False)
        self.other = User.objects.create_user(username='other-owner')
        self.other_org = Organization.objects.create(owner=self.other, name='Other')
        self.client.force_login(self.owner)

    def call(self, path, data=None, method='get'):
        url = '/api/workspace/sms/' + path + '/'
        if method == 'get':
            return self.client.get(url, data or {})
        return getattr(self.client, method)(url, json.dumps(data or {}), content_type='application/json')

    def save(self, **updates):
        data = {'sender_id': 'School', 'token': 'test-only-secret-token', 'enabled': True}
        data.update(updates)
        return self.call('settings', data, 'patch')

    def test_defaults_and_encrypted_token_never_returned(self):
        response = self.call('settings')
        self.assertFalse(response.json()['has_token'])
        self.assertFalse(SmsGateway.objects.exists())
        response = self.save()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['has_token'])
        self.assertNotIn('test-only-secret-token', response.content.decode())
        self.assertNotIn('encrypted_token', response.json())
        gateway = SmsGateway.objects.get()
        self.assertNotEqual(gateway.encrypted_token, 'test-only-secret-token')
        self.assertEqual(sparrow.decrypt_token(gateway.encrypted_token), 'test-only-secret-token')
        self.assertIn('no-store', response['Cache-Control'])

    def test_blank_preserves_token_replace_and_remove(self):
        self.save()
        before = SmsGateway.objects.get().encrypted_token
        self.assertEqual(self.call('settings', {'token': '', 'sender_id': 'NewID'}, 'patch').status_code, 200)
        self.assertEqual(SmsGateway.objects.get().encrypted_token, before)
        self.save(token='replacement-test-token')
        self.assertEqual(sparrow.decrypt_token(SmsGateway.objects.get().encrypted_token), 'replacement-test-token')
        response = self.call('settings', {'clear_token': True}, 'patch')
        self.assertFalse(response.json()['has_token'])
        self.assertFalse(response.json()['enabled'])

    def test_settings_and_actions_are_owner_only_and_tenant_scoped(self):
        self.save()
        self.client.force_login(self.manager)
        response = self.call('settings')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['can_manage'])
        self.assertNotIn('test-only-secret-token', response.content.decode())
        for path, method in [('settings', 'patch'), ('credits', 'post'), ('test', 'post'), ('attempts', 'get')]:
            self.assertEqual(self.call(path, {}, method).status_code, 403)
        self.client.force_login(self.other)
        self.assertFalse(self.call('settings').json()['has_token'])
        self.assertEqual(self.call('attempts').json()['count'], 0)
        self.assertEqual(self.call('credits', {}, 'post').status_code, 400)

    def test_invalid_settings_do_not_create_partial_rows(self):
        for data in [{'enabled': True}, {'token': [], 'sender_id': 'School'}, {'api_endpoint': 'http://localhost/private'}, {'token': 'abc', 'clear_token': True}, {'enabled': 'true'}]:
            self.assertEqual(self.call('settings', data, 'patch').status_code, 400)
            self.assertFalse(SmsGateway.objects.exists())

    @patch('organizations.sms_api.sparrow.credits', return_value={'credits_available': '50', 'credits_consumed': '10'})
    def test_credit_check_uses_decrypted_token_and_no_sms(self, check):
        self.save()
        response = self.call('credits', {}, 'post')
        self.assertEqual(response.json()['credits_available'], '50')
        check.assert_called_once_with('test-only-secret-token')
        self.assertFalse(SmsTestAttempt.objects.exists())

    @patch('organizations.sms_api.sparrow.send', return_value=1)
    def test_real_test_send_is_logged_queued_and_idempotent(self, send):
        self.save()
        payload = {'request_id': str(uuid4()), 'recipient': '+977 9841000000', 'message': 'Test message'}
        first = self.call('test', payload, 'post')
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json()['status'], 'Queued')
        self.assertIn('not confirmed', first.json()['detail'])
        second = self.call('test', payload, 'post')
        self.assertEqual(first.json()['id'], second.json()['id'])
        send.assert_called_once_with('test-only-secret-token', 'School', '9841000000', 'Test message\nSchool')
        payload['message'] = 'Changed text'
        self.assertEqual(self.call('test', payload, 'post').status_code, 409)
        self.assertEqual(self.call('attempts').json()['count'], 1)
        self.client.force_login(self.other)
        self.assertEqual(self.call('attempts').json()['count'], 0)

    @patch('organizations.sms_api.sparrow.send')
    def test_disabled_gateway_invalid_number_and_missing_request_id_do_not_send(self, send):
        self.save(enabled=False)
        data = {'request_id': str(uuid4()), 'recipient': '9841000000', 'message': 'Test'}
        self.assertEqual(self.call('test', data, 'post').status_code, 400)
        self.save()
        for update in [{'recipient': '9841000000,9841000001'}, {'message': ''}, {'request_id': 'bad'}]:
            self.assertEqual(self.call('test', {**data, **update}, 'post').status_code, 400)
        send.assert_not_called()
        self.assertFalse(SmsTestAttempt.objects.exists())

    @patch('organizations.sms_api.sparrow.send', side_effect=sparrow.ProviderError('Check Sparrow before retrying.', uncertain=True))
    def test_unknown_outcome_never_automatically_retries(self, send):
        self.save()
        data = {'request_id': str(uuid4()), 'recipient': '9841000000', 'message': 'Test'}
        self.assertEqual(self.call('test', data, 'post').json()['status'], 'Unknown')
        self.assertEqual(self.call('test', data, 'post').json()['status'], 'Unknown')
        self.assertEqual(send.call_count, 1)

    @patch('organizations.sms_api.sparrow.send', side_effect=sparrow.ProviderError('Sparrow rejected the sender ID.'))
    def test_provider_failure_is_not_reported_as_delivery(self, send):
        self.save()
        data = {'request_id': str(uuid4()), 'recipient': '9841000000', 'message': 'Test'}
        self.assertEqual(self.call('test', data, 'post').json()['status'], 'Failed')

    def test_wrong_encryption_key_can_be_recovered_by_replacing_token(self):
        self.save()
        from cryptography.fernet import Fernet
        with override_settings(SMS_CREDENTIAL_KEY=Fernet.generate_key().decode()):
            response = self.call('credits', {}, 'post')
            self.assertEqual(response.status_code, 400)
            self.assertIn('cannot be decrypted', response.json()['error'])
            self.assertEqual(self.save(token='fresh-token').status_code, 200)
            self.assertEqual(sparrow.decrypt_token(SmsGateway.objects.get().encrypted_token), 'fresh-token')


class SparrowAdapterTests(SimpleTestCase):
    def response(self, data, status=200):
        response = MagicMock()
        response.status = status
        response.read.return_value = json.dumps(data).encode()
        response.__enter__.return_value = response
        return response

    @patch('organizations.sparrow.request.build_opener')
    def test_send_uses_fixed_https_post_fields_and_queued_code(self, opener):
        opener.return_value.open.return_value = self.response({'response_code': 200, 'count': 1})
        self.assertEqual(sparrow.send('dummy-secret', 'School', '9841000000', 'Test'), 1)
        req = opener.return_value.open.call_args.args[0]
        self.assertEqual(req.full_url, sparrow.SEND_URL)
        self.assertEqual(req.method, 'POST')
        self.assertNotIn('dummy-secret', req.full_url)
        self.assertIn(b'token=dummy-secret', req.data)
        self.assertIn(b'from=School', req.data)
        self.assertEqual(opener.return_value.open.call_args.kwargs['timeout'], 15)

    @patch('organizations.sparrow.request.build_opener')
    def test_credit_request_is_get_and_validates_numeric_balance(self, opener):
        opener.return_value.open.return_value = self.response({'response_code': 200, 'credits_available': '45.5', 'credits_consumed': 2})
        self.assertEqual(sparrow.credits('dummy-secret')['credits_available'], '45.5')
        self.assertEqual(opener.return_value.open.call_args.args[0].method, 'GET')
        opener.return_value.open.return_value = self.response({'response_code': 200, 'credits_available': 'NaN', 'credits_consumed': 2})
        with self.assertRaises(sparrow.ProviderError):
            sparrow.credits('dummy-secret')

    @patch('organizations.sparrow.request.build_opener')
    def test_provider_error_mapping_never_echoes_upstream_response_or_secret(self, opener):
        opener.return_value.open.side_effect = HTTPError('https://api.sparrowsms.com/?token=dummy-secret', 403, 'Forbidden', {}, BytesIO(b'{"response_code":1002,"response":"dummy-secret"}'))
        with self.assertRaises(sparrow.ProviderError) as result:
            sparrow.send('dummy-secret', 'School', '9841000000', 'Test')
        self.assertNotIn('dummy-secret', str(result.exception))
        self.assertIn('API token', str(result.exception))
        self.assertFalse(result.exception.uncertain)

    @patch('organizations.sparrow.request.build_opener')
    def test_transport_failures_are_unknown_and_never_retried(self, opener):
        opener.return_value.open.side_effect = URLError('https://host/?token=dummy-secret')
        with self.assertRaises(sparrow.ProviderError) as result:
            sparrow.send('dummy-secret', 'School', '9841000000', 'Test')
        self.assertTrue(result.exception.uncertain)
        self.assertNotIn('dummy-secret', str(result.exception))
        self.assertEqual(opener.return_value.open.call_count, 1)
        self.assertIsNone(sparrow.NoRedirect().redirect_request(None, None, 302, '', {}, 'http://unsafe'))
