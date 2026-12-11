import base64
import hashlib
from urllib.parse import urlsplit
from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .workspace_api import endpoint, body, integer, paginate, InvalidRequest
from .models import Notification, PushSubscription
from .notifications import serialize, emit


def inbox(request):
    return Notification.objects.filter(recipient=request.user, organization=request.scope.organization)


@endpoint(['GET', 'POST'])
def notifications(request):
    rows = inbox(request)
    if request.method == 'POST':
        data = body(request)
        if data.get('action') == 'read_all':
            # A high-water mark prevents marking unseen arrivals as read.
            through = integer(data.get('through'), 'latest notification')
            rows.filter(pk__lte=through, read_at__isnull=True).update(read_at=timezone.now())
        elif data.get('action') in ('read', 'unread'):
            row = get_object_or_404(rows, pk=integer(data.get('id'), 'notification'))
            rows.filter(pk=row.pk).update(read_at=timezone.now() if data['action'] == 'read' else None)
        else: raise InvalidRequest('Choose read, unread or read_all.')
        return JsonResponse({'unread_count': rows.filter(read_at__isnull=True).count()})
    unread = rows.filter(read_at__isnull=True).count()
    if request.GET.get('unread') == 'true': rows = rows.filter(read_at__isnull=True)
    response = paginate(request, rows, serialize)
    # paginate returns a JsonResponse in the workspace API.
    import json
    payload = json.loads(response.content)
    payload.update(unread_count=unread, push_configured=push_configured(),
        public_key=getattr(settings, 'WEBPUSH_PUBLIC_KEY', '') if push_configured() else '')
    return JsonResponse(payload)


def push_configured():
    return bool(getattr(settings, 'WEBPUSH_PRIVATE_KEY', '') and getattr(settings, 'WEBPUSH_PUBLIC_KEY', '') and getattr(settings, 'WEBPUSH_SUBJECT', ''))


def validate_subscription(value):
    if not isinstance(value, dict): raise InvalidRequest('Provide a browser push subscription.')
    endpoint_url = value.get('endpoint', '')
    if not isinstance(endpoint_url, str) or len(endpoint_url) > 2048: raise InvalidRequest('Invalid push endpoint.')
    try:
        parsed = urlsplit(endpoint_url)
        port = parsed.port
    except ValueError: raise InvalidRequest('Invalid push endpoint.')
    hosts = ('fcm.googleapis.com', 'updates.push.services.mozilla.com', 'push.services.mozilla.com', 'web.push.apple.com', 'wns.windows.com', 'notify.windows.com')
    host = parsed.hostname or ''
    if parsed.scheme != 'https' or parsed.username or parsed.password or port not in (None, 443) or parsed.fragment or not any(host == h or host.endswith('.'+h) for h in hosts):
        raise InvalidRequest('Unsupported browser push service.')
    keys = value.get('keys')
    if not isinstance(keys, dict): raise InvalidRequest('Missing browser encryption keys.')
    for key, size in [('p256dh', 65), ('auth', 16)]:
        item = keys.get(key)
        try:
            if not isinstance(item, str) or len(item) > 200: raise ValueError
            decoded = base64.b64decode(item + '=' * (-len(item) % 4), altchars=b'-_', validate=True)
            if len(decoded) != size or (key == 'p256dh' and decoded[0] != 4): raise ValueError
            if key == 'p256dh':
                from cryptography.hazmat.primitives.asymmetric import ec
                ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), decoded)
        except (ValueError, TypeError): raise InvalidRequest('Invalid browser encryption keys.')
    return {'endpoint': endpoint_url, 'keys': {key: keys[key] for key in ('p256dh', 'auth')}}


@endpoint(['POST', 'DELETE'])
def subscriptions(request):
    data = body(request)
    if request.method == 'DELETE':
        endpoint_url = data.get('endpoint')
        if not isinstance(endpoint_url, str): raise InvalidRequest('Provide the browser endpoint.')
        PushSubscription.objects.filter(user=request.user, endpoint_hash=hashlib.sha256(endpoint_url.encode()).hexdigest()).delete()
        return JsonResponse({'enabled': False})
    if not push_configured(): raise InvalidRequest('Browser push is not configured on the server yet. In-app notifications remain available.')
    subscription = validate_subscription(data.get('subscription'))
    # One browser subscription belongs to the currently authenticated account.
    PushSubscription.objects.update_or_create(endpoint_hash=hashlib.sha256(subscription['endpoint'].encode()).hexdigest(),
        defaults={'user': request.user, 'subscription': subscription})
    return JsonResponse({'enabled': True})


@endpoint(['POST'])
def test_notification(request):
    import uuid
    emit(request.scope.organization, [request.user], f'test:{uuid.uuid4()}', 'test', 'Browser notifications are connected',
        f'{request.scope.organization.name}: open this notification to return to your workspace.', '/dashboard')
    return JsonResponse({'queued': True})
