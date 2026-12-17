"""Company-group setup and consolidated, read-only operational reporting."""
from functools import wraps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.http import JsonResponse, Http404
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from .models import OrganizationGroup, GroupMembership, OrganizationAccess, Organization, Branch, User, Employee, Sale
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
    return rows if user.is_superuser else rows.filter(memberships__user=user, memberships__role='admin')


def organization_data(user, organization):
    level, branch_id = access_level(user, organization)
    branches = organization.branches.all()
    if branch_id:
        branches = branches.filter(pk=branch_id)
    return {'id': organization.pk, 'name': organization.name, 'group_id': organization.group_id,
            'group_name': organization.group.name if organization.group_id else '', 'access_role': level,
            'branches': list(branches.values('id', 'name', 'status'))}


@group_endpoint(['GET'])
def organizations(request):
    rows = available_organizations(request.user).select_related('group')
    groups = OrganizationGroup.objects.filter(organizations__in=rows).distinct()
    return JsonResponse({'organizations': [organization_data(request.user, row) for row in rows],
                         'groups': [{'id': row.pk, 'name': row.name, 'can_manage': manageable_groups(request.user).filter(pk=row.pk).exists()} for row in groups],
                         'can_create_group': request.user.is_superuser or rows.filter(owner=request.user).exists()})


@group_endpoint(['POST'])
@transaction.atomic
def create_group(request):
    data = body(request)
    org = get_object_or_404(available_organizations(request.user), pk=integer(data.get('organization'), 'organization'))
    if not request.user.is_superuser and (org.owner_id != request.user.pk or not request.user.is_organization_user):
        raise PermissionDenied
    org = Organization.objects.select_for_update().get(pk=org.pk)
    if org.group_id:
        raise InvalidRequest('This organization already belongs to a group.')
    name = data.get('name', '')
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
        raise InvalidRequest('Enter a group name of 1–200 characters.')
    group = OrganizationGroup.objects.create(name=name.strip(), created_by=request.user)
    GroupMembership.objects.create(group=group, user=request.user, role='admin')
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
        if not request.user.is_superuser and (org.owner_id != request.user.pk or not request.user.is_organization_user):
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
        assignments = OrganizationAccess.objects.filter(organization__group=group).select_related('user', 'organization', 'branch')
        return JsonResponse({'members': [{'id': row.pk, 'user_id': row.user_id, 'username': row.user.username, 'name': row.user.get_full_name() or row.user.username, 'role': row.role} for row in rows],
            'assignments': [{'id': row.pk, 'username': row.user.username, 'organization': row.organization_id, 'organization_name': row.organization.name, 'branch': row.branch_id, 'branch_name': row.branch.name if row.branch_id else '', 'role': row.role} for row in assignments]})
    data = body(request)
    if request.method == 'DELETE':
        if data.get('assignment'):
            get_object_or_404(OrganizationAccess, organization__group=group, pk=integer(data['assignment'], 'assignment')).delete()
        else:
            member = get_object_or_404(GroupMembership, group=group, pk=integer(data.get('id'), 'membership'))
            if member.role == 'admin' and not group.memberships.filter(role='admin').exclude(pk=member.pk).exists():
                raise InvalidRequest('Keep at least one group administrator.')
            member.delete()
    else:
        user = get_object_or_404(User, username=data.get('username', ''), is_active=True)
        role = data.get('role')
        if data.get('organization'):
            org = get_object_or_404(group.organizations, pk=integer(data['organization'], 'organization'))
            if role not in ('admin', 'manager', 'viewer'):
                raise InvalidRequest('Choose an organization access role.')
            branch = get_object_or_404(org.branches, pk=integer(data['branch'], 'branch')) if data.get('branch') else None
            assignment = OrganizationAccess.objects.filter(user=user, organization=org).first() or OrganizationAccess(user=user, organization=org)
            assignment.role, assignment.branch = role, branch
            assignment.full_clean()
            assignment.save()
        else:
            if role not in ('admin', 'viewer'):
                raise InvalidRequest('Choose administrator or reporting viewer.')
            member = GroupMembership.objects.filter(group=group, user=user).first()
            if member and member.role == 'admin' and role != 'admin' and not group.memberships.filter(role='admin').exclude(pk=member.pk).exists():
                raise InvalidRequest('Keep at least one group administrator.')
            GroupMembership.objects.update_or_create(group=group, user=user, defaults={'role': role})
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
    # Ordinary employees keep their existing personal/branch screens; consolidated reporting is managerial.
    return [scope for scope in scopes if scope.manage_employees]


@group_endpoint(['GET'])
def overview(request):
    from . import report_api
    result = []
    for scope in reporting_scopes(request):
        data = report_api.bases(scope)
        if scope.access_role in ('manager', 'legacy'):
            data['sms'] = data['sms'].filter(branch__in=scope.branches)
        branch = request.GET.get('branch', 'all')
        if branch != 'all':
            branch_id = integer(branch, 'branch')
            if not scope.branches.filter(pk=branch_id).exists():
                continue
            data = {key: queryset.filter(**{('inquiry__branch_id' if key == 'followups' else 'branch_id'): branch_id}) for key, queryset in data.items()}
        filtered = {key: dates(request, data[key], report_api.DATE_FIELDS[key]) for key in ('customers', 'inquiries', 'sales', 'projects', 'work', 'sms')}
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
        queryset = scope.employees if kind == 'employees' else report_api.bases(scope)[kind]
        if kind == 'sms' and scope.access_role in ('manager', 'legacy'):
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
