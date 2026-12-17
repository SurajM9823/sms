"""Session authentication for the React client; independent of HTML views."""
import json
from django.contrib.auth import authenticate, login, logout
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from .models import Organization, Employee
from .organization_access import available_organizations


def payload(user, organization_id=None):
    from .workspace_api import Scope
    from django.core.exceptions import PermissionDenied
    try:
        scope = Scope(user, organization_id)
    except PermissionDenied:
        scope = None
    organization = scope.organization if scope else None
    branch = scope.branches.first() if scope and not scope.owner and scope.branches.count() == 1 else None
    employee = Employee.objects.select_related('designation').filter(user=user).first()
    role = user.role if user.role_id and organization and user.role.organization_id == organization.pk else None
    return {'user': {
        'id': user.pk, 'username': user.username, 'first_name': user.first_name,
        'last_name': user.last_name, 'email': user.email,
        'user_type': 'superuser' if user.is_superuser else ('organization_owner' if scope and scope.owner else 'branch_user'),
        'is_employee': employee is not None and user.branch_id is not None and organization is not None and user.branch.organization_id == organization.pk,
        'read_only': scope.read_only if scope else False,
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
    if user is None or (user.branch_id and (user.branch.status or '').lower() != 'active' and not available_organizations(user).exists()):
        return JsonResponse({'error': 'Invalid username or password.'}, status=401)
    login(request, user)
    return JsonResponse(payload(user))


@never_cache
@require_GET
def me(request):
    if not request.user.is_authenticated or (request.user.branch_id and (request.user.branch.status or '').lower() != 'active' and not available_organizations(request.user).exists()):
        return JsonResponse({'error': 'Authentication required.'}, status=401)
    from .organization_access import selected_organization
    profile = payload(request.user, selected_organization(request))
    if profile['user']['organization'] is None:
        request.session.pop('active_organization_id', None)
        profile = payload(request.user)
    return JsonResponse(profile)


@never_cache
@require_POST
def switch_organization(request):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication required.'}, status=401)
    from .workspace_api import Scope
    from django.core.exceptions import PermissionDenied
    try:
        data = json.loads(request.body)
        organization_id = data.get('organization') if isinstance(data, dict) else None
        if type(organization_id) is not int:
            raise ValueError
        scope = Scope(request.user, organization_id)
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'Choose an organization.'}, status=400)
    except PermissionDenied:
        return JsonResponse({'error': 'You do not have access to this organization.'}, status=403)
    request.session['active_organization_id'] = scope.organization.pk
    return JsonResponse(payload(request.user, scope.organization.pk))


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
