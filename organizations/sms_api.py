import re
from uuid import UUID
from django.db import transaction
from django.http import JsonResponse
from .models import SmsGateway, SmsTestAttempt
from .workspace_api import endpoint, body, InvalidRequest, paginate
from . import sparrow
from .sms_rendering import saved_identity, render_message


def gateway_data(gateway, owner, organization=None, branch=None):
    organization_name, branch_name = saved_identity(organization.pk, branch.pk if branch and branch.organization_id == organization.pk else None) if organization else ('', '')
    return {'provider': 'sparrow', 'provider_name': 'Sparrow SMS', 'api_endpoint': sparrow.SEND_URL,
            'sender_id': gateway.sender_id if gateway else '', 'enabled': gateway.enabled if gateway else False,
            'has_token': bool(gateway and gateway.encrypted_token), 'can_manage': owner,
            'updated_at': gateway.updated_at if gateway else None, 'organization_name': organization_name, 'branch_name': branch_name}


def credentials(gateway):
    if gateway is None or not gateway.encrypted_token:
        raise InvalidRequest('Save your Sparrow API token first.')
    try:
        return sparrow.decrypt_token(gateway.encrypted_token)
    except sparrow.CredentialsError as error:
        raise InvalidRequest(str(error)) from None


@endpoint(['GET', 'PATCH'])
def settings(request):
    scope = request.scope
    gateway = SmsGateway.objects.filter(organization=scope.organization).first()
    if request.method == 'GET':
        return JsonResponse(gateway_data(gateway, scope.has_permission('manage_sms', organization=True), scope.organization, request.scope.branch))
    scope.require_permission('manage_sms', organization=True)
    data = body(request)
    if set(data) - {'sender_id', 'token', 'clear_token', 'enabled'}:
        raise InvalidRequest('Unsupported SMS setting. Sparrow uses a fixed HTTPS endpoint.')
    with transaction.atomic():
        gateway, _ = SmsGateway.objects.get_or_create(organization=scope.organization)
        gateway = SmsGateway.objects.select_for_update().get(pk=gateway.pk)
        sender = data.get('sender_id', gateway.sender_id)
        token = data.get('token', '')
        enabled = data.get('enabled', gateway.enabled)
        clear = data.get('clear_token', False)
        if not isinstance(sender, str) or len(sender.strip()) > 30 or any(ord(char) < 32 for char in sender):
            raise InvalidRequest('Enter a sender ID of up to 30 characters.')
        if not isinstance(token, str) or len(token) > 2048 or any(char.isspace() for char in token.strip()):
            raise InvalidRequest('Enter a valid API token without spaces.')
        if not isinstance(enabled, bool) or not isinstance(clear, bool):
            raise InvalidRequest('Enabled and clear_token must be true or false.')
        token = token.strip()
        if clear and token:
            raise InvalidRequest('Choose either replacing or removing the saved token.')
        if clear:
            gateway.encrypted_token, enabled = '', False
        elif token:
            try:
                gateway.encrypted_token = sparrow.encrypt_token(token)
            except sparrow.CredentialsError as error:
                raise InvalidRequest(str(error)) from None
        if enabled and (not gateway.encrypted_token or not sender.strip()):
            raise InvalidRequest('A saved token and approved sender ID are required before enabling SMS.')
        gateway.sender_id, gateway.enabled, gateway.updated_by = sender.strip(), enabled, request.user
        gateway.full_clean()
        gateway.save()
    return JsonResponse(gateway_data(gateway, True, scope.organization, request.scope.branch))


@endpoint(['POST'])
def check_credits(request):
    request.scope.require_permission('manage_sms', organization=True)
    gateway = SmsGateway.objects.filter(organization=request.scope.organization).first()
    token = credentials(gateway)
    try:
        return JsonResponse(sparrow.credits(token))
    except sparrow.ProviderError as error:
        return JsonResponse({'error': error.detail}, status=502)


def attempt_data(attempt):
    return {'id': attempt.pk, 'request_id': str(attempt.request_id), 'recipient': attempt.recipient,
            'message': attempt.message, 'sender_id': attempt.sender_id, 'status': attempt.status,
            'detail': attempt.detail, 'sms_count': attempt.sms_count, 'created_at': attempt.created_at}


@endpoint(['GET'])
def attempts(request):
    request.scope.require_permission('manage_sms', organization=True)
    return paginate(request, SmsTestAttempt.objects.filter(organization=request.scope.organization), attempt_data)


@endpoint(['POST'])
def test_send(request):
    scope = request.scope
    scope.require_permission('manage_sms', organization=True)
    data = body(request)
    mobile, text = data.get('recipient'), data.get('message')
    if not isinstance(mobile, str):
        raise InvalidRequest('Enter a 10-digit Nepal mobile number.')
    mobile = re.sub(r'[\s()-]', '', mobile)
    if mobile.startswith('+977'):
        mobile = mobile[4:]
    elif mobile.startswith('977') and len(mobile) == 13:
        mobile = mobile[3:]
    if not re.fullmatch(r'9[678][0-9]{8}', mobile):
        raise InvalidRequest('Enter one valid 10-digit Nepal mobile number.')
    if not isinstance(text, str) or not text.strip() or len(text) > 1000:
        raise InvalidRequest('Enter a test message of 1-1000 characters.')
    text = text.strip()
    original_text = text
    branch = request.scope.branch
    organization_name, branch_name = saved_identity(scope.organization.pk,
        branch.pk if branch and branch.organization_id == scope.organization.pk else None)
    text = render_message(text, organization_name, branch_name, {'mobile': mobile})
    try:
        request_id = UUID(str(data.get('request_id', '')))
    except ValueError:
        raise InvalidRequest('A unique request_id is required for the test send.')
    previous = SmsTestAttempt.objects.filter(organization=scope.organization, request_id=request_id).first()
    if previous:
        if previous.recipient != mobile or previous.message not in (text, original_text):
            return JsonResponse({'error': 'This request ID was already used for another test.'}, status=409)
        return JsonResponse(attempt_data(previous), status=202 if previous.status == 'Sending' else 200)
    gateway = SmsGateway.objects.filter(organization=scope.organization).first()
    if not gateway or not gateway.enabled or not gateway.sender_id:
        raise InvalidRequest('Save the gateway settings and enable SMS before sending a test.')
    token = credentials(gateway)
    # Commit the unique attempt before contacting Sparrow; duplicate requests never resend.
    with transaction.atomic():
        attempt, created = SmsTestAttempt.objects.get_or_create(organization=scope.organization, request_id=request_id,
            defaults={'requested_by': request.user, 'recipient': mobile, 'message': text, 'sender_id': gateway.sender_id})
    if not created:
        if attempt.recipient != mobile or attempt.message not in (text, original_text):
            return JsonResponse({'error': 'This request ID was already used for another test.'}, status=409)
        return JsonResponse(attempt_data(attempt), status=202 if attempt.status == 'Sending' else 200)
    if not SmsGateway.objects.filter(pk=gateway.pk, enabled=True, encrypted_token=gateway.encrypted_token, sender_id=gateway.sender_id).exists():
        attempt.status, attempt.detail = 'Failed', 'Live SMS was disabled or gateway settings changed before sending.'
        attempt.save(update_fields=['status', 'detail'])
        return JsonResponse(attempt_data(attempt))
    try:
        attempt.sms_count = sparrow.send(token, gateway.sender_id, mobile, text)
        attempt.status, attempt.detail = 'Queued', 'Sparrow accepted the message for delivery. Handset delivery is not confirmed.'
    except sparrow.ProviderError as error:
        attempt.status = 'Unknown' if error.uncertain else 'Failed'
        attempt.detail = error.detail
    attempt.save(update_fields=['status', 'detail', 'sms_count'])
    return JsonResponse(attempt_data(attempt))
