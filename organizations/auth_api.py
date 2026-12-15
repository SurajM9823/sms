"""Session authentication for the React client; independent of HTML views."""
import json
from django.contrib.auth import authenticate, login, logout
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from .models import Organization, Employee


def payload(user):
    branch = user.branch
    organization = branch.organization if branch else Organization.objects.filter(owner=user).first()
    employee = Employee.objects.select_related('designation').filter(user=user).first()
    role = user.role
    return {'user': {
        'id': user.pk, 'username': user.username, 'first_name': user.first_name,
        'last_name': user.last_name, 'email': user.email,
        'user_type': 'superuser' if user.is_superuser else ('organization_owner' if organization and organization.owner_id == user.pk else 'branch_user'),
        'is_employee': employee is not None,
        'role': {'id': role.pk, 'name': role.name} if role else None,
        'organization': {'id': organization.pk, 'name': organization.name, 'email': organization.email, 'phone': organization.phone, 'address': organization.address} if organization else None,
        'branch': {'id': branch.pk, 'name': branch.name, 'code': branch.code} if branch else None,
        'employee': {'designation': {'id': employee.designation_id, 'name': employee.designation.name},
                     'phone': employee.phone, 'joined_on': employee.joined_on, 'address': employee.address} if employee else None,
    }}


@never_cache
@require_GET
def csrf(request):
    return JsonResponse({'csrfToken': get_token(request)})


@never_cache
@require_POST
def sign_in(request):
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict) or not isinstance(data.get('username'), str) or not isinstance(data.get('password'), str):
            raise ValueError
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'Provide a JSON username and password.'}, status=400)
    user = authenticate(request, username=data['username'], password=data['password'])
    if user is None or (user.branch_id and (user.branch.status or '').lower() != 'active' and not Organization.objects.filter(owner=user).exists()):
        return JsonResponse({'error': 'Invalid username or password.'}, status=401)
    login(request, user)
    return JsonResponse(payload(user))


@never_cache
@require_GET
def me(request):
    if not request.user.is_authenticated or (request.user.branch_id and (request.user.branch.status or '').lower() != 'active' and not Organization.objects.filter(owner=request.user).exists()):
        return JsonResponse({'error': 'Authentication required.'}, status=401)
    return JsonResponse(payload(request.user))


@never_cache
@require_POST
def sign_out(request):
    if request.user.is_authenticated and request.content_type == 'application/json':
        try:
            import hashlib
            from .models import PushSubscription
            data = json.loads(request.body)
            endpoint = data.get('push_endpoint') if isinstance(data, dict) else None
            if isinstance(endpoint, str) and endpoint:
                PushSubscription.objects.filter(user=request.user, endpoint_hash=hashlib.sha256(endpoint.encode()).hexdigest()).delete()
        except (ValueError, UnicodeDecodeError):
            pass
    logout(request)
    from django.http import HttpResponse
    return HttpResponse(status=204)


def csrf_failure(request, reason=''):
    if request.path.startswith(('/api/auth/', '/api/workspace/')):
        return JsonResponse({'error': 'CSRF verification failed. Refresh and retry.'}, status=403)
    from django.views.csrf import csrf_failure as default_failure
    return default_failure(request, reason=reason)
