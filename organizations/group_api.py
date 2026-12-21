"""Company-group setup and consolidated, read-only operational reporting."""
from functools import wraps

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.http import JsonResponse, Http404
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from .models import (
    OrganizationGroup, GroupMembership, OrganizationMembership, BranchMembership,
    OrganizationAccess, Organization, Branch, User, Employee, Sale,
)
from .organization_access import available_organizations, access_level
from .workspace_api import Scope, body, integer, InvalidRequest, paginate, dates
from .workspace_exports import export_response


def group_endpoint(methods):
    def decorate(view):
        @never_cache
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return JsonResponse({'error': 'Authentication required.'}, status=401)
            if request.method not in methods:
                response = JsonResponse({'error': 'Method not allowed.'}, status=405)
                response['Allow'] = ', '.join(methods)
                return response
            try:
                return view(request, *args, **kwargs)
            except PermissionDenied:
                return JsonResponse({'error': 'You do not have permission for this action.'}, status=403)
            except Http404:
                return JsonResponse({'error': 'Record not found.'}, status=404)
            except InvalidRequest as error:
                return JsonResponse({'error': error.message}, status=400)
            except ValidationError as error:
                return JsonResponse({'error': '; '.join(error.messages)}, status=400)
            except IntegrityError:
                return JsonResponse({'error': 'Conflicting record. Refresh and retry.'}, status=409)
        return wrapped
    return decorate


def manageable_groups(user):
    rows = OrganizationGroup.objects.all()
    return rows if user.is_superuser else rows.filter(Q(created_by=user) | Q(organizations__owner=user)).distinct()


def organization_data(user, organization):
    level, branch_id = access_level(user, organization)
    branches = organization.branches.all()
    if branch_id is not None:
        branches = branches.filter(pk__in=branch_id if isinstance(branch_id, (list, tuple)) else [branch_id])
    is_owner = user.is_superuser or organization.owner_id == user.pk
    org_access_manager = is_owner or OrganizationAccess.objects.filter(
        user=user, organization=organization, permission='manage_access', branch__isnull=True,
    ).exists()
    manageable_branch_ids = list(organization.branches.values_list('pk', flat=True)) if org_access_manager else list(
        organization.branches.filter(permission_grants__user=user,
            permission_grants__permission='manage_access').values_list('pk', flat=True).distinct()
    )
    permission_names = [name for name, _ in OrganizationAccess._meta.get_field('permission').choices]
    delegable_permissions_by_branch = {
        str(branch_pk): (
            permission_names if is_owner else [permission for permission in permission_names
                if permission not in ('manage_access', 'manage_organization') and OrganizationAccess.objects.filter(
                    user=user, organization=organization, permission=permission,
                ).filter(Q(branch__isnull=True) | Q(branch_id=branch_pk)).exists()]
        )
        for branch_pk in manageable_branch_ids
    }
    return {
        "id": organization.pk,
        "name": organization.name,
        "group_id": organization.group_id,
        "group_name": organization.group.name if organization.group_id else "",
        "access_role": level,
        "can_manage_access": bool(
            is_owner or
            OrganizationAccess.objects.filter(
                user=user, organization=organization, permission="manage_access",
            ).exists()
        ),
        "is_owner": is_owner,
        "can_manage_org_access": org_access_manager,
        "manageable_access_branch_ids": manageable_branch_ids,
        "manageable_access_branches": list(organization.branches.filter(pk__in=manageable_branch_ids).values('id', 'name', 'status')),
        "delegable_permissions_by_branch": delegable_permissions_by_branch,
        "branches": list(branches.values("id", "name", "status")),
    }


@group_endpoint(["GET"])
def organizations(request):
    rows = available_organizations(request.user).select_related("group")
    visible_group_ids = rows.exclude(group_id__isnull=True).values_list('group_id', flat=True)
    groups = OrganizationGroup.objects.filter(pk__in=visible_group_ids).distinct()
    return JsonResponse(
        {
            "organizations": [organization_data(request.user, row) for row in rows],
            "groups": [
                {
                    "id": row.pk,
                    "name": row.name,
                    "can_manage": manageable_groups(request.user).filter(pk=row.pk).exists(),
                }
                for row in groups
            ],
            "can_create_group": request.user.is_superuser or rows.filter(owner=request.user).exists(),
        }
    )


@group_endpoint(['GET', 'POST', 'DELETE'])
@transaction.atomic
def organization_access(request, pk):
    scope = Scope(request.user, pk)
    if request.method == 'GET':
        scope.require_permission('manage_access')
        can_manage_org_access = scope.has_permission('manage_access', organization=True)
        branch_scope = scope.organization.branches.all() if can_manage_org_access else scope.organization.branches.filter(
            permission_grants__user=scope.user, permission_grants__permission='manage_access',
        ).distinct()
        branch_members = branch_scope.filter(memberships__isnull=False)
        memberships = OrganizationMembership.objects.filter(organization=scope.organization) if can_manage_org_access else OrganizationMembership.objects.none()
        access_rows = OrganizationAccess.objects.filter(organization=scope.organization)
        if not can_manage_org_access:
            access_rows = access_rows.filter(branch__in=branch_scope)
        return JsonResponse({
            'organization_members': list(memberships.select_related('user').values('id', 'user_id', 'user__username')),
            'branch_members': list(branch_members
                .values('memberships__id', 'memberships__user_id', 'memberships__user__username', 'id', 'name')),
            'permissions': list(access_rows
                .select_related('user', 'branch').values('id', 'user_id', 'user__username', 'branch_id', 'permission')),
        })

    scope.require_permission('manage_access')
    data = body(request)
    action = data.get('action')
    user = get_object_or_404(User, pk=integer(data.get('user'), 'user'), is_active=True)
    if action == 'member':
        scope.require_permission('manage_access', organization=True)
        membership, created = OrganizationMembership.objects.get_or_create(user=user, organization=scope.organization)
        if request.method == 'DELETE':
            membership.delete()
        return JsonResponse({'saved': request.method == 'POST', 'created': created})

    if action == 'branch_member':
        branch = get_object_or_404(scope.organization.branches, pk=integer(data.get('branch'), 'branch'))
        if not scope.has_permission('manage_access', branch.pk):
            raise PermissionDenied
        membership, created = BranchMembership.objects.get_or_create(user=user, branch=branch)
        if request.method == 'DELETE':
            membership.delete()
        return JsonResponse({'saved': request.method == 'POST', 'created': created})

    if action == 'permission':
        grant_id = data.get('id')
        if request.method == 'DELETE':
            grant = get_object_or_404(OrganizationAccess, pk=integer(grant_id, 'permission grant'), organization=scope.organization)
            if not scope.owner and (grant.branch_id is None or not scope.has_permission('manage_access', grant.branch_id)):
                raise PermissionDenied
            grant.delete()
            return JsonResponse({'deleted': True})

        permission = data.get('permission')
        if permission not in dict(OrganizationAccess._meta.get_field('permission').choices):
            raise InvalidRequest('Choose a valid permission.')
        branch = None
        if data.get('branch'):
            branch = get_object_or_404(scope.organization.branches, pk=integer(data['branch'], 'branch'))
            if not scope.owner and not scope.has_permission('manage_access', branch.pk):
                raise PermissionDenied
        elif not scope.owner:
            raise PermissionDenied
        if not scope.owner and (permission in ('manage_access', 'manage_organization') or not scope.has_permission(permission, branch.pk if branch else None)):
            raise PermissionDenied
        grant = OrganizationAccess(user=user, organization=scope.organization, branch=branch, permission=permission)
        grant.full_clean()
        grant.save()
        return JsonResponse({'id': grant.pk, 'saved': True}, status=201)

    raise InvalidRequest('Choose a membership or permission action.')


@group_endpoint(['GET'])
def organization_access_users(request, pk):
    """Find accounts that an organization access manager can assign relationships or permissions to."""
    scope = Scope(request.user, pk)
    scope.require_permission('manage_access')
    query = request.GET.get('q', '').strip()
    if len(query) < 2:
        return JsonResponse({'results': []})
    users = User.objects.filter(is_active=True).filter(
        Q(username__icontains=query) | Q(email__icontains=query) |
        Q(first_name__icontains=query) | Q(last_name__icontains=query)
    ).order_by('username')[:20]
    return JsonResponse({'results': [
        {
            'id': user.pk,
            'username': user.username,
            'name': user.get_full_name() or user.username,
            'email': user.email,
        }
        for user in users
    ]})


@group_endpoint(['POST'])
@transaction.atomic
def create_group(request):
    data = body(request)
    org = get_object_or_404(available_organizations(request.user), pk=integer(data.get('organization'), 'organization'))
    if not request.user.is_superuser and org.owner_id != request.user.pk:
        raise PermissionDenied
    org = Organization.objects.select_for_update().get(pk=org.pk)
    if org.group_id:
        raise InvalidRequest('This organization already belongs to a group.')
    name = data.get('name', '')
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
        raise InvalidRequest('Enter a group name of 1–200 characters.')
    group = OrganizationGroup.objects.create(name=name.strip(), created_by=request.user)
    GroupMembership.objects.get_or_create(group=group, user=request.user)
    org.group = group
    org.save(update_fields=['group'])
    return JsonResponse({'id': group.pk, 'name': group.name}, status=201)


@group_endpoint(['POST'])
@transaction.atomic
def add_organization(request, pk):
    group = get_object_or_404(manageable_groups(request.user), pk=pk)
    data = body(request)
    if data.get('organization'):
        # Existing companies can only be linked by their owner or the platform administrator.
        org = get_object_or_404(Organization.objects.select_for_update(), pk=integer(data['organization'], 'organization'))
        if not request.user.is_superuser and org.owner_id != request.user.pk:
            raise PermissionDenied
        if org.group_id:
            raise InvalidRequest('This organization already belongs to a group; no company was moved.')
        org.group = group
        org.save(update_fields=['group'])
    else:
        name = data.get('name', '')
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
            raise InvalidRequest('Enter an organization name of 1–200 characters.')
        org = Organization(owner=request.user, group=group, name=name.strip(),
                           email=data.get('email', ''), phone=data.get('phone', ''), address=data.get('address', ''))
        org.full_clean()
        org.save()
    return JsonResponse(organization_data(request.user, org), status=201)


@group_endpoint(['GET', 'POST', 'DELETE'])
@transaction.atomic
def memberships(request, pk):
    group = get_object_or_404(manageable_groups(request.user).select_for_update(), pk=pk)
    if request.method == 'GET':
        rows = group.memberships.select_related('user').order_by('user__username')
        return JsonResponse({'members': [{'id': row.pk, 'user_id': row.user_id, 'username': row.user.username, 'name': row.user.get_full_name() or row.user.username} for row in rows]})
    data = body(request)
    if request.method == 'DELETE':
        member = get_object_or_404(GroupMembership, group=group, pk=integer(data.get('id'), 'membership'))
        member.delete()
    else:
        user = get_object_or_404(User, username=data.get('username', ''), is_active=True)
        GroupMembership.objects.get_or_create(group=group, user=user)
    return JsonResponse({'saved': True})


def reporting_scopes(request):
    rows = available_organizations(request.user)
    group = request.GET.get('group')
    if group and group != 'all':
        rows = rows.filter(group_id=integer(group, 'group'))
    organization = request.GET.get('organization')
    if organization and organization != 'all':
        rows = rows.filter(pk=integer(organization, 'organization'))
        if not rows.exists():
            raise PermissionDenied
    scopes = [Scope(request.user, row.pk) for row in rows]
    return [scope for scope in scopes if scope.has_permission('view_reports') and scope.has_permission('view_organization')]


@group_endpoint(['GET'])
def overview(request):
    from . import report_api
    result = []
    for scope in reporting_scopes(request):
        data = report_api.bases(scope)
        if not scope.has_permission('view_sms'):
            data.pop('sms', None)
        else:
            data['sms'] = data['sms'].filter(branch__in=scope.branches)
        branch = request.GET.get('branch', 'all')
        if branch != 'all':
            branch_id = integer(branch, 'branch')
            if not scope.branches.filter(pk=branch_id).exists():
                continue
            data = {key: queryset.filter(**{('inquiry__branch_id' if key == 'followups' else 'branch_id'): branch_id}) for key, queryset in data.items()}
        filtered = {key: dates(request, data[key], report_api.DATE_FIELDS[key]) for key in ('customers', 'inquiries', 'sales', 'projects', 'work', 'sms') if key in data}
        sales = filtered['sales']
        total = sales.aggregate(total=Sum('amount'))['total'] or 0
        employees = scope.employees.filter(user__is_active=True)
        if branch != 'all':
            employees = employees.filter(user__branch_id=branch_id)
        result.append({'id': scope.organization.pk, 'name': scope.organization.name, 'group': scope.organization.group.name if scope.organization.group_id else '',
            'branches': 1 if branch != 'all' else scope.branches.count(), 'employees': employees.count(),
            **{key: filtered[key].count() for key in filtered if key != 'sales'}, 'sales_count': sales.count(), 'sales_total': format(total, '.2f')})
    return JsonResponse({'results': result, 'currency': 'NPR'})


@group_endpoint(['GET'])
def records(request):
    from . import report_api
    from django.db.models import F, Value, CharField, DecimalField
    from django.db.models.functions import Cast, Concat
    kind = request.GET.get('kind', 'sales')
    # name, customer/contact, status, amount, date, organization path, branch path, route
    specs = {
        'customers': ('name', 'mobile', 'status', None, 'created_at', 'organization', 'branch', '/customers/'),
        'inquiries': ('requirements', 'customer__name', 'status', 'estimated_value', 'created_at', 'customer__organization', 'branch', '/customers/inquiries'),
        'sales': ('reference', 'customer__name', None, 'amount', 'date', 'organization', 'branch', '/sales'),
        'projects': ('name', 'customer__name', 'status', 'estimated_value', 'created_at', 'organization', 'branch', '/projects/'),
        'work': ('title', 'customer__name', 'status', None, 'due_at', 'organization', 'branch', '/work/'),
        'sms': ('recipient_name', 'recipient', 'status', None, 'created_at', 'organization', 'branch', '/sms/history'),
        'employees': ('user__username', 'phone', 'user__is_active', None, 'joined_on', 'user__branch__organization', 'user__branch', '/employees'),
        'daily': ('work_completed', 'employee__user__username', None, None, 'date', 'branch__organization', 'branch', '/employees/daily'),
        'field': ('work_details', 'employee__user__username', None, None, 'date', 'branch__organization', 'branch', '/employees/field'),
        'visits': ('notes', 'customer__name', 'activity_type', None, 'occurred_at', 'customer__organization', 'branch', '/reports/visits'),
    }
    if kind not in specs:
        raise InvalidRequest('Choose a valid report type.')
    name, contact, status, amount, date, org, branch, route = specs[kind]
    combined = None
    scopes = reporting_scopes(request)
    search = request.GET.get('search', '').strip()
    selected_branch = request.GET.get('branch', 'all')
    for scope in scopes:
        if kind == 'sms' and not scope.has_permission('view_sms'):
            continue
        queryset = scope.employees if kind == 'employees' else report_api.bases(scope)[kind]
        if kind == 'sms':
            queryset = queryset.filter(branch__in=scope.branches)
        if selected_branch != 'all':
            queryset = queryset.filter(**{branch + '_id': integer(selected_branch, 'branch')})
        queryset = dates(request, queryset, date + ('__date' if date in ('created_at', 'due_at', 'occurred_at') else ''))
        if search:
            queryset = queryset.filter(Q(**{name + '__icontains': search}) | Q(**{contact + '__icontains': search}) | Q(**{org + '__name__icontains': search}))
        state = request.GET.get('status', 'all')
        if state != 'all' and status:
            if status == 'user__is_active':
                if state not in ('Active', 'Inactive'):
                    raise InvalidRequest('Choose Active or Inactive.')
                queryset = queryset.filter(user__is_active=state == 'Active')
            else:
                queryset = queryset.filter(**{status: state})
        def text(field):
            return Cast(F(field), CharField()) if field else Value('', output_field=CharField())
        values = queryset.order_by().annotate(_org_id=F(org + '_id'), _org=text(org + '__name'), _branch=text(branch + '__name'),
            _name=text(name), _contact=text(contact), _status=text(status), _amount=text(amount), _date=text(date),
            _numeric_amount=F(amount) if amount else Value(0, output_field=DecimalField(max_digits=14,decimal_places=2))).values('pk', '_org_id', '_org', '_branch', '_name', '_contact', '_status', '_amount', '_date', '_numeric_amount').distinct()
        combined = values if combined is None else combined.union(values)
    if combined is None:
        return JsonResponse({'results': [], 'count': 0, 'page': 1, 'page_size': 15, 'total_pages': 1})
    ordering = {'date_desc':'-_date', 'date_asc':'_date', 'organization':'_org', 'name':'_name', 'amount_desc':'-_numeric_amount'}
    sort = request.GET.get('sort', 'date_desc')
    if sort not in ordering:
        raise InvalidRequest('Choose a valid sort order.')
    combined = combined.order_by(ordering[sort], '-pk', '_org_id')
    def serialize(row):
        detail = route + str(row['pk']) if route.endswith('/') else route
        state = row['_status'] or ''
        if kind == 'employees':
            state = 'Active' if state in ('1', 'true', 'True') else 'Inactive'
        return {'id': row['pk'], 'organization_id': row['_org_id'], 'organization': row['_org'], 'branch': row['_branch'] or '',
                'name': row['_name'] or '', 'contact': row['_contact'] or '', 'status': state, 'amount': row['_amount'] or '',
                'date': (row['_date'] or '')[:10], 'url': detail}
    if request.GET.get('format') in ('csv', 'xlsx', 'print'):
        output = [serialize(row) for row in combined]
        return export_response(request, 'Group ' + kind, ['Organization', 'Branch', 'Record', 'Customer / contact', 'Status', 'Amount (NPR)', 'Date'],
                               [[row[key] for key in ('organization', 'branch', 'name', 'contact', 'status', 'amount', 'date')] for row in output])
    return paginate(request, combined, serialize)
