import json
from functools import wraps
from datetime import date

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q, Count, Prefetch, Value, F
from django.db.models.functions import Concat
from django.http import JsonResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache

from .models import (
    Organization, Branch, User, Role, Designation, Employee, DailyReport, FieldReport,
    BranchMembership, OrganizationMembership, OrganizationAccess,
)
from .workspace_forms import BranchDetailsForm, AccountForm, EmployeeDetailsForm, DailyReportForm, FieldReportForm
from .workspace_exports import export_response


class InvalidRequest(Exception):
    def __init__(self, message, fields=None):
        self.message, self.fields = message, fields


def endpoint(methods):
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
                from .organization_access import selected_organization
                request.scope = Scope(request.user, selected_organization(request))
                if request.method in ('GET', 'HEAD', 'OPTIONS') and not request.scope.has_permission('view_organization'):
                    raise PermissionDenied
                return view(request, *args, **kwargs)
            except InvalidRequest as error:
                return JsonResponse({'error': error.message, 'fields': error.fields or {}}, status=400)
            except PermissionDenied:
                return JsonResponse({'error': 'You do not have permission for this action.'}, status=403)
            except Http404:
                return JsonResponse({'error': 'Record not found.'}, status=404)
            except ValidationError as error:
                return JsonResponse({'error': '; '.join(error.messages)}, status=400)
            except IntegrityError:
                return JsonResponse({'error': 'This record conflicts with an existing record. Refresh and retry.'}, status=409)
        return wrapped
    return decorate


class Scope:
    def __init__(self, user, organization_id=None):
        from .organization_access import available_organizations, access_level
        self.user = user
        owned = Organization.objects.filter(owner=user).order_by('pk').first()
        if organization_id is not None:
            try:
                organization_id = int(organization_id)
            except (TypeError, ValueError):
                raise PermissionDenied
            self.organization = available_organizations(user).filter(pk=organization_id).first()
        else:
            self.organization = owned or available_organizations(user).first()
        if not self.organization:
            raise PermissionDenied
        level, branch_id = access_level(user, self.organization)
        self.access_role = level
        self.owner = user.is_superuser or self.organization.owner_id == user.pk
        self.branches = Branch.objects.filter(organization=self.organization)
        if branch_id is not None:
            self.branches = self.branches.filter(pk__in=branch_id if isinstance(branch_id, (list, tuple)) else [branch_id])
        elif not self.owner:
            from .models import OrganizationAccess
            view_grants = OrganizationAccess.objects.filter(user=user, organization=self.organization, permission='view_organization')
            org_wide = view_grants.filter(branch__isnull=True).exists()
            if not org_wide:
                granted_ids = view_grants.filter(branch__isnull=False).values_list('branch_id', flat=True)
                self.branches = self.branches.filter(pk__in=granted_ids)
        branch_candidates = self.branches.filter(pk=branch_id or user.branch_id).first() if isinstance(branch_id, int) or (branch_id is None and user.branch_id) else None
        self.branch = branch_candidates or (self.branches.first() if self.branches.count() == 1 else None)
        self.branch_id = self.branch.pk if self.branch else None
        self.employees = Employee.objects.filter(user__branch__in=self.branches).select_related('user__branch', 'user__role', 'designation')
        self.manage_employees = self.owner or self.has_permission('manage_employees')
        self.read_only = not self.owner and not any(self.has_permission(key) for key in (
            'manage_organization', 'manage_access', 'manage_branches', 'manage_employees', 'manage_work', 'manage_sales', 'manage_projects',
            'manage_documents', 'manage_forms', 'manage_inventory', 'manage_leave', 'manage_schedule',
            'manage_sms', 'manage_chat',
        ))

    def has_permission(self, permission, branch=None, organization=False):
        if self.owner:
            return True
        from .models import OrganizationAccess
        rows = OrganizationAccess.objects.filter(user=self.user, organization=self.organization, permission=permission)
        if organization:
            return rows.filter(branch__isnull=True).exists()
        if branch is not None:
            branch_id = getattr(branch, 'pk', branch)
            return rows.filter(Q(branch__isnull=True) | Q(branch_id=branch_id)).exists()
        return rows.exists()

    def require_permission(self, permission, branch=None, organization=False):
        if not self.has_permission(permission, branch, organization):
            raise PermissionDenied
        if not self.owner and branch is not None:
            branch_id = getattr(branch, 'pk', branch)
            self.branches = self.branches.model.objects.filter(organization=self.organization, pk=branch_id)
            self.employees = Employee.objects.filter(user__branch__in=self.branches).select_related('user__branch', 'user__role', 'designation')
            self.branch = self.branches.first()
            self.branch_id = self.branch.pk if self.branch else None
        elif branch is None and not self.owner:
            from .models import OrganizationAccess
            if not OrganizationAccess.objects.filter(user=self.user, organization=self.organization, permission=permission, branch__isnull=True).exists():
                branch_ids = OrganizationAccess.objects.filter(
                    user=self.user, organization=self.organization, permission=permission,
                    branch__status='Active',
                ).values_list('branch_id', flat=True)
                self.branches = self.branches.filter(pk__in=branch_ids)
                self.employees = Employee.objects.filter(user__branch__in=self.branches).select_related('user__branch', 'user__role', 'designation')
                self.branch = self.branches.first() if self.branches.count() == 1 else None
                self.branch_id = self.branch.pk if self.branch else None

    def require_owner(self):
        self.require_permission('manage_organization', organization=True)

    def require_manager(self):
        self.require_permission('manage_employees')


def body(request):
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, UnicodeDecodeError):
        raise InvalidRequest('Provide a JSON object.')


def valid(form):
    if not form.is_valid():
        raise InvalidRequest('Please correct the highlighted fields.', dict(form.errors))
    return form


def integer(value, label, minimum=1, maximum=None):
    try:
        number = int(value)
    except (ValueError, TypeError):
        raise InvalidRequest(f'Invalid {label}.')
    if number < minimum or (maximum is not None and number > maximum):
        raise InvalidRequest(f'Invalid {label}.')
    return number


def filtered_branch(request, queryset, field):
    branch = request.GET.get('branch')
    if branch and branch != 'all':
        queryset = queryset.filter(**{field: integer(branch, 'branch')})
    return queryset


def dates(request, queryset, field):
    start, end = request.GET.get('from'), request.GET.get('to')
    for key, value in [('gte', start), ('lte', end)]:
        if value:
            try:
                parsed = date.fromisoformat(value)
            except ValueError:
                raise InvalidRequest('Use dates in YYYY-MM-DD format.')
            queryset = queryset.filter(**{f'{field}__{key}': parsed})
    if start and end and start > end:
        raise InvalidRequest('Start date must be before the end date.')
    return queryset


def paginate(request, queryset, serialize):
    size = integer(request.GET.get('page_size', 15), 'page size', maximum=100)
    number = integer(request.GET.get('page', 1), 'page')
    paginator = Paginator(queryset, size)
    page = paginator.get_page(number)
    return JsonResponse({'results': [serialize(row) for row in page], 'count': paginator.count,
                         'page': page.number, 'page_size': size, 'total_pages': paginator.num_pages})


def branch_data(branch):
    if hasattr(branch, 'admins'):
        admin = branch.admins[0] if branch.admins else None
    else:
        admin = branch.users.filter(role__organization=branch.organization, role__can_manage_users=True, is_active=True).order_by('pk').first()
    return {'id': branch.pk, 'name': branch.name, 'code': branch.code, 'email': branch.email,
            'phone': branch.phone, 'address': branch.address, 'manager_name': branch.manager_name,
            'status': branch.status, 'employee_count': branch.employee_total if hasattr(branch, 'employee_total') else Employee.objects.filter(user__branch=branch).count(),
            'admin': {'id': admin.pk, 'name': admin.get_full_name() or admin.username, 'username': admin.username, 'email': admin.email} if admin else None}


def employee_data(employee):
    user = employee.user
    return {'id': employee.pk, 'employee_code': employee.employee_code, 'first_name': user.first_name,
            'last_name': user.last_name, 'full_name': user.get_full_name() or user.username,
            'email': user.email, 'username': user.username, 'user_id': user.pk,
            'branch': {'id': user.branch_id, 'name': user.branch.name},
            'role': {'id': user.role_id, 'name': user.role.name} if user.role_id else None,
            'designation': {'id': employee.designation_id, 'name': employee.designation.name},
            'phone': employee.phone, 'department': employee.department, 'joined_on': employee.joined_on,
            'date_of_birth': employee.date_of_birth, 'daily_report_required': employee.daily_report_required,
            'address': employee.address, 'status': 'Active' if user.is_active else 'Inactive'}


@endpoint(['GET'])
def bootstrap(request):
    scope = request.scope
    from .models import OrganizationAccess
    permission_names = [name for name, _ in OrganizationAccess._meta.get_field('permission').choices]
    branch_ids = list(scope.organization.branches.values_list('pk', flat=True)) if scope.owner else list(
        OrganizationAccess.objects.filter(user=scope.user, organization=scope.organization,
            permission='manage_access', branch__isnull=False).values_list('branch_id', flat=True)
    )
    org_access_manager = scope.owner or OrganizationAccess.objects.filter(
        user=scope.user, organization=scope.organization, permission='manage_access', branch__isnull=True
    ).exists()
    if org_access_manager:
        branch_ids = list(scope.organization.branches.values_list('pk', flat=True))
    else:
        branch_ids = list(scope.organization.branches.filter(pk__in=branch_ids).values_list('pk', flat=True))
    delegable_permissions = {
        str(branch_id): (
            permission_names if scope.owner else [permission for permission in permission_names
                if permission not in ('manage_access', 'manage_organization') and scope.has_permission(permission, branch_id)]
        )
        for branch_id in branch_ids
    }
    schedule_branch_ids = list(scope.organization.branches.values_list('pk', flat=True)) if scope.owner else list(
        OrganizationAccess.objects.filter(user=scope.user, organization=scope.organization,
            permission='manage_schedule', branch__isnull=False).values_list('branch_id', flat=True)
    )
    if OrganizationAccess.objects.filter(user=scope.user, organization=scope.organization,
            permission='manage_schedule', branch__isnull=True).exists():
        schedule_branch_ids = list(scope.organization.branches.values_list('pk', flat=True))
    else:
        schedule_branch_ids = list(scope.organization.branches.filter(pk__in=schedule_branch_ids).values_list('pk', flat=True))
    permissions = {permission: scope.has_permission(permission) for permission in permission_names}
    permissions.update({
        'is_owner': scope.owner,
        'manage_access_organization': scope.has_permission('manage_access', organization=True),
        'manageable_access_branch_ids': branch_ids,
        'manageable_access_branches': list(scope.organization.branches.filter(pk__in=branch_ids).values('id', 'name', 'status')),
        'delegable_permissions_by_branch': delegable_permissions,
        'manage_sms_organization': scope.has_permission('manage_sms', organization=True),
        'manage_leave_organization': scope.has_permission('manage_leave', organization=True),
        'manage_schedule_organization': scope.has_permission('manage_schedule', organization=True),
        'manage_schedule_branch_ids': schedule_branch_ids,
        'manageable_schedule_branches': list(scope.organization.branches.filter(pk__in=schedule_branch_ids).values('id', 'name', 'status')),
        'manage_branches': scope.has_permission('manage_branches', organization=True),
        'manage_employees': scope.manage_employees,
        'view_all_branches': scope.branches.count() > 1 or scope.owner,
        'read_only': scope.read_only,
    })
    return JsonResponse({'organization': {'id':scope.organization.pk,'name':scope.organization.name}, 'permissions': permissions,
                         'branches': list(scope.branches.order_by('name', 'pk').values('id', 'name', 'status')),
                         'customer_branches': list(scope.organization.branches.order_by('name', 'pk').values('id', 'name', 'status')),
                         'roles': list(scope.organization.roles.values('id', 'name', 'can_manage_users')),
                         'designations': list(scope.organization.designations.values('id', 'name')),
                         'employees': [{'id': e.pk, 'name': e.user.get_full_name() or e.user.username, 'user_id': e.user_id, 'branch_id': e.user.branch_id, 'status': 'Active' if e.user.is_active else 'Inactive'} for e in scope.employees.order_by('user__first_name', 'pk')]})


@endpoint(['GET', 'POST'])
def lookups(request, kind):
    model = {'roles': Role, 'designations': Designation}.get(kind)
    if model is None:
        raise Http404
    scope = request.scope
    if request.method == 'GET':
        return JsonResponse({'results': list(model.objects.filter(organization=scope.organization).values('id', 'name'))})
    scope.require_permission('manage_employees')
    data = body(request)
    name = data.get('name')
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        raise InvalidRequest('Enter a name of 1-100 characters.')
    manage = data.get('can_manage_users', False)
    if not isinstance(manage, bool):
        raise InvalidRequest('Administrator access must be true or false.')
    if model is Role and manage:
        scope.require_permission('manage_employees')
    obj = model.objects.filter(organization=scope.organization, name__iexact=name.strip()).first()
    if obj is None:
        with transaction.atomic():
            obj = model.objects.create(organization=scope.organization, name=name.strip(), **({'can_manage_users': manage} if model is Role else {}))
    return JsonResponse({'id': obj.pk, 'name': obj.name}, status=201)


def create_admin(scope, branch, data):
    form = valid(AccountForm(data))
    role = Role.objects.filter(organization=scope.organization, can_manage_users=True).first()
    if role is None:
        name = 'Branch Admin'
        while Role.objects.filter(organization=scope.organization, name__iexact=name).exists():
            name += ' (admin)'
        role = Role.objects.create(organization=scope.organization, name=name, can_manage_users=True)
    user = form.save(commit=False)
    user.branch, user.role, user.is_organization_user = branch, role, False
    user.save()
    BranchMembership.objects.get_or_create(user=user, branch=branch)
    OrganizationMembership.objects.get_or_create(user=user, organization=scope.organization)
    OrganizationAccess.objects.get_or_create(user=user, organization=scope.organization, branch=branch, permission='view_organization')
    OrganizationAccess.objects.get_or_create(user=user, organization=scope.organization, branch=branch, permission='manage_employees')
    OrganizationAccess.objects.get_or_create(user=user, organization=scope.organization, branch=branch, permission='manage_work')
    return user


@endpoint(['GET', 'POST'])
def branches(request):
    scope = request.scope
    if request.method == 'POST':
        scope.require_permission('manage_branches', organization=True)
        data = body(request)
        with transaction.atomic():
            branch = valid(BranchDetailsForm(data, organization=scope.organization)).save()
            if data.get('admin') is not None:
                if not isinstance(data['admin'], dict):
                    raise InvalidRequest('Provide administrator account details.')
                create_admin(scope, branch, data['admin'])
        return JsonResponse(branch_data(branch), status=201)
    queryset = scope.branches.annotate(employee_total=Count('users__employee', distinct=True)).prefetch_related(Prefetch('users', queryset=User.objects.filter(role__organization=scope.organization, role__can_manage_users=True, is_active=True).order_by('pk'), to_attr='admins')).order_by('name', 'pk')
    search = request.GET.get('search', '').strip()
    if search:
        queryset = queryset.filter(Q(name__icontains=search) | Q(code__icontains=search) | Q(address__icontains=search) | Q(manager_name__icontains=search) | Q(phone__icontains=search) | Q(email__icontains=search) | (Q(users__role__can_manage_users=True) & (Q(users__username__icontains=search) | Q(users__first_name__icontains=search) | Q(users__last_name__icontains=search)))).distinct()
    queryset = filtered_branch(request, queryset, 'pk')
    status = request.GET.get('status')
    if status and status != 'all':
        if status not in ('Active', 'Inactive'):
            raise InvalidRequest('Invalid status.')
        queryset = queryset.filter(status=status)
    if request.GET.get('format') in ('csv', 'xlsx', 'print'):
        rows = []
        for branch in queryset:
            record = branch_data(branch)
            rows.append([branch.name, branch.code, branch.address, branch.phone, record['admin']['username'] if record['admin'] else '', branch.status, record['employee_count']])
        return export_response(request, 'Branches', ['Name', 'Code', 'Address', 'Phone', 'Admin username', 'Status', 'Employees'], rows)
    return paginate(request, queryset, branch_data)


@endpoint(['GET', 'PATCH'])
def branch_detail(request, pk):
    scope = request.scope
    branch = get_object_or_404(scope.branches, pk=pk)
    if request.method == 'PATCH':
        scope.require_permission('manage_branches', branch=branch.pk)
        data = body(request)
        initial = {name: getattr(branch, name) for name in BranchDetailsForm._meta.fields}
        initial.update(data)
        with transaction.atomic():
            branch = valid(BranchDetailsForm(initial, organization=scope.organization, instance=branch)).save()
    return JsonResponse(branch_data(branch))


@endpoint(['POST'])
def branch_admin(request, pk):
    request.scope.require_permission('manage_branches', branch=pk)
    branch = get_object_or_404(request.scope.branches, pk=pk)
    with transaction.atomic():
        create_admin(request.scope, branch, body(request))
    return JsonResponse(branch_data(branch), status=201)


def employee_queryset(request):
    queryset = request.scope.employees.order_by('user__first_name', 'user__last_name', 'pk')
    queryset = filtered_branch(request, queryset, 'user__branch_id')
    search = request.GET.get('search', '').strip()
    if search:
        queryset = queryset.annotate(display_name=Concat('user__first_name', Value(' '), 'user__last_name')).filter(Q(display_name__icontains=search) | Q(user__first_name__icontains=search) | Q(user__last_name__icontains=search) | Q(user__username__icontains=search) | Q(user__email__icontains=search) | Q(employee_code__icontains=search) | Q(phone__icontains=search) | Q(designation__name__icontains=search) | Q(department__icontains=search))
    status = request.GET.get('status')
    if status and status != 'all':
        if status not in ('Active', 'Inactive'):
            raise InvalidRequest('Invalid status.')
        queryset = queryset.filter(user__is_active=status == 'Active')
    required = request.GET.get('required')
    if required and required != 'all':
        if required not in ('true', 'false'):
            raise InvalidRequest('Invalid daily report filter.')
        queryset = queryset.filter(daily_report_required=required == 'true')
    if request.GET.get('designation') and request.GET['designation'] != 'all':
        queryset = queryset.filter(designation_id=integer(request.GET['designation'], 'designation'))
    if request.GET.get('department'):
        queryset = queryset.filter(department__icontains=request.GET['department'])
    if request.GET.get('birthday') == 'true':
        queryset = queryset.exclude(date_of_birth__isnull=True)
    if request.GET.get('month'):
        queryset = queryset.filter(date_of_birth__month=integer(request.GET['month'], 'month', maximum=12))
    return dates(request, queryset, 'joined_on')


def save_employee(request, employee=None):
    scope = request.scope
    scope.require_manager()
    data = body(request)
    if employee:
        initial = {name: getattr(employee, name) for name in EmployeeDetailsForm._meta.fields}
        initial.update({'branch': employee.user.branch_id, 'role': employee.user.role_id,
                        'first_name': employee.user.first_name, 'last_name': employee.user.last_name,
                        'email': employee.user.email, 'status': 'Active' if employee.user.is_active else 'Inactive'})
        initial.update(data)
        data = initial
    # All account/profile changes commit together or not at all.
    with transaction.atomic():
        form = valid(EmployeeDetailsForm(data, instance=employee, branches=scope.branches, organization=scope.organization))
        if employee:
            user = employee.user
            if user.is_superuser or user.is_staff or (not scope.owner and user.pk == scope.organization.owner_id):
                raise PermissionDenied
        elif data.get('existing_user'):
            user = get_object_or_404(User.objects.filter(branch__in=scope.branches, is_superuser=False, is_staff=False, employee__isnull=True).exclude(pk=scope.organization.owner_id), pk=integer(data['existing_user'], 'existing user'))
            if user.branch_id != form.cleaned_data['branch'].pk:
                raise InvalidRequest('The selected account must belong to the employee branch.')
        else:
            user = valid(AccountForm(data)).save(commit=False)
        for name in ['first_name', 'last_name', 'email']:
            setattr(user, name, form.cleaned_data[name])
        user.branch, user.role = form.cleaned_data['branch'], form.cleaned_data['role']
        user.is_active = form.cleaned_data['status'] == 'Active'
        user.is_organization_user = bool(user.pk == scope.organization.owner_id and user.is_organization_user)
        user.save()
        branch = form.cleaned_data['branch']
        BranchMembership.objects.get_or_create(user=user, branch=branch)
        OrganizationMembership.objects.get_or_create(user=user, organization=scope.organization)
        OrganizationAccess.objects.get_or_create(user=user, organization=scope.organization, branch=branch, permission='view_organization')
        if form.cleaned_data['role'].can_manage_users:
            OrganizationAccess.objects.get_or_create(user=user, organization=scope.organization, branch=branch, permission='manage_employees')
            OrganizationAccess.objects.get_or_create(user=user, organization=scope.organization, branch=branch, permission='manage_work')
        employee = form.save(commit=False)
        employee.user = user
        employee.full_clean()
        employee.save()
    return employee


@endpoint(['GET', 'POST'])
def employees(request):
    if request.method == 'POST':
        return JsonResponse(employee_data(save_employee(request)), status=201)
    queryset = employee_queryset(request)
    if request.GET.get('format') in ('csv', 'xlsx', 'print'):
        return export_response(request, 'Employees', ['Code', 'Name', 'Branch', 'Designation', 'Department', 'Phone', 'Email', 'Username', 'Joining date', 'Birthday', 'Daily report required', 'Status'],
                               ([row.employee_code, row.user.get_full_name() or row.user.username, row.user.branch.name, row.designation.name, row.department, row.phone, row.user.email, row.user.username, row.joined_on, row.date_of_birth, 'Yes' if row.daily_report_required else 'No', 'Active' if row.user.is_active else 'Inactive'] for row in queryset))
    return paginate(request, queryset, employee_data)


@endpoint(['GET', 'PATCH'])
def employee_detail(request, pk):
    employee = get_object_or_404(request.scope.employees, pk=pk)
    if request.method == 'PATCH':
        employee = save_employee(request, employee)
    return JsonResponse(employee_data(employee))


@endpoint(['GET'])
def available_users(request):
    request.scope.require_manager()
    users = User.objects.filter(branch__in=request.scope.branches, employee__isnull=True, is_staff=False, is_superuser=False).exclude(pk=request.scope.organization.owner_id).order_by('username')
    return JsonResponse({'results': list(users.values('id', 'username', 'first_name', 'last_name', 'email', 'branch_id'))})


def report_data(report):
    data = {'id': report.pk, 'employee_id': report.employee_id,
            'employee_name': report.employee.user.get_full_name() or report.employee.user.username,
            'branch_id': report.branch_id, 'branch_name': report.branch.name,
            'date': report.date, 'submitted_at': report.submitted_at}
    fields = ['work_completed', 'work_pending', 'remarks'] if isinstance(report, DailyReport) else ['customer_or_org', 'location', 'purpose', 'work_details', 'outcome', 'next_follow_up']
    data.update({name: getattr(report, name) for name in fields})
    data.update(source_mode=report.source_mode,revision=report.revision,linked_sources=[link.snapshot for link in report.evidence.all()])
    return data


def report_config(kind):
    if kind == 'daily':
        return DailyReport, DailyReportForm, ['work_completed', 'work_pending', 'remarks']
    if kind == 'field':
        return FieldReport, FieldReportForm, ['customer_or_org', 'location', 'purpose', 'work_details', 'outcome', 'next_follow_up']
    raise Http404


@endpoint(['GET', 'POST'])
def reports(request, kind):
    model, form_class, fields = report_config(kind)
    scope = request.scope
    if request.method == 'POST':
        employees = scope.employees if scope.manage_employees else scope.employees.filter(user=request.user)
        from .report_linking import prepare,save_links,save_history
        data,sources,mode=prepare(scope,kind,body(request))
        form = valid(form_class(data, employees=employees,linked=bool(sources)))
        with transaction.atomic():
            report = form.save(commit=False)
            report.branch = report.employee.user.branch
            report.source_mode=mode
            report.full_clean()
            report.save()
            save_links(report,sources,kind)
            save_history(report,kind,request.user)
        return JsonResponse(report_data(report), status=201)
    queryset = model.objects.filter(branch__in=scope.branches).select_related('employee__user', 'branch').prefetch_related('evidence').order_by('-date', '-pk')
    if not scope.manage_employees:queryset=queryset.filter(employee__user=request.user)
    queryset = filtered_branch(request, queryset, 'branch_id')
    queryset = dates(request, queryset, 'date')
    if request.GET.get('source_mode'):queryset=queryset.filter(source_mode=request.GET['source_mode'])
    if request.GET.get('employee') and request.GET['employee'] != 'all':
        queryset = queryset.filter(employee_id=integer(request.GET['employee'], 'employee'))
    search = request.GET.get('search', '').strip()
    if search:
        queryset = queryset.annotate(display_name=Concat('employee__user__first_name', Value(' '), 'employee__user__last_name'))
        condition = Q(display_name__icontains=search) | Q(employee__user__first_name__icontains=search) | Q(employee__user__last_name__icontains=search)
        for field in fields:
            if field != 'next_follow_up':
                condition |= Q(**{f'{field}__icontains': search})
        condition |= Q(evidence__snapshot__title__icontains=search)|Q(evidence__snapshot__customer__icontains=search)|Q(evidence__snapshot__project__icontains=search)
        queryset = queryset.filter(condition).distinct()
    if request.GET.get('format') in ('csv', 'xlsx', 'print'):
        return export_response(request, kind.title() + ' Reports', ['Employee', 'Branch', 'Date', *[field.replace('_', ' ').title() for field in fields],'Entry mode','Linked records'],
                               ([report.employee.user.get_full_name() or report.employee.user.username, report.branch.name, report.date, *[getattr(report, field) for field in fields],report.source_mode,'\n'.join(f'{link.snapshot["key"]} | {link.snapshot["title"]} | {link.snapshot["customer"]} | {link.snapshot["status"]}' for link in report.evidence.all())] for report in queryset))
    return paginate(request, queryset, report_data)


@endpoint(['GET','PATCH', 'DELETE'])
def report_detail(request, kind, pk):
    model, form_class, fields = report_config(kind)
    scope = request.scope
    report = get_object_or_404(model.objects.filter(branch__in=scope.branches), pk=pk)
    if not scope.manage_employees and report.employee.user_id != request.user.pk:
        raise PermissionDenied
    if request.method=='GET':
        result=report_data(report)
        result['history']=[{'id':entry.pk,'actor':entry.actor.get_full_name() or entry.actor.username if entry.actor else 'Former user','reason':entry.reason,'created_at':entry.created_at,'data':entry.data} for entry in report.history.select_related('actor').all()]
        return JsonResponse(result)
    if request.method == 'DELETE':
        report.delete()
        return JsonResponse({'deleted': True})
    data = {name: getattr(report, name) for name in fields}
    data.update({'employee': report.employee_id, 'date': report.date})
    incoming = body(request)
    if 'employee' in incoming and str(incoming['employee']) != str(report.employee_id):
        raise InvalidRequest('A submitted report cannot be moved to another employee.')
    data.update(incoming)
    from .report_linking import prepare,save_links,save_history
    expected=integer(incoming.get('revision',report.revision),'revision',minimum=0)
    reason=str(incoming.get('reason','')).strip()
    if (report.source_mode!='manual' or incoming.get('source_mode','manual')!='manual') and not reason:raise InvalidRequest('Add a reason for changing this linked report.')
    if len(reason)>1000:raise InvalidRequest('Use a correction reason under 1000 characters.')
    data,sources,mode=prepare(scope,kind,data,report)
    with transaction.atomic():
        if not model.objects.filter(pk=report.pk,revision=expected).update(revision=F('revision')+1):raise InvalidRequest('This report changed. Reload before saving.')
        if not report.history.exists():save_history(report,kind,request.user,'Original saved report')
        report = valid(form_class(data, employees=Employee.objects.filter(pk=report.employee_id), instance=report,linked=bool(sources))).save(commit=False)
        report.revision=expected+1
        report.source_mode=mode
        report.full_clean()
        report.save()
        save_links(report,sources,kind)
        save_history(report,kind,request.user,reason)
    return JsonResponse(report_data(report))


@endpoint(['GET'])
def missing_reports(request):
    try:
        day = date.fromisoformat(request.GET.get('date', timezone.localdate().isoformat()))
    except ValueError:
        raise InvalidRequest('Use a date in YYYY-MM-DD format.')
    from .leave_requests import approved_full_day_leave_employee_ids
    from .schedule_api import non_working_branch_ids_for_day
    queryset = request.scope.employees.filter(user__is_active=True, daily_report_required=True).filter(Q(joined_on__isnull=True) | Q(joined_on__lte=day)).exclude(pk__in=DailyReport.objects.filter(date=day, branch_id=F('employee__user__branch_id')).values('employee_id')).exclude(pk__in=approved_full_day_leave_employee_ids(request.scope.organization, day)).order_by('user__first_name', 'pk')
    queryset = filtered_branch(request, queryset, 'user__branch_id')
    if request.GET.get('employee') and request.GET['employee'] != 'all':
        queryset = queryset.filter(pk=integer(request.GET['employee'], 'employee'))
    off_branches = non_working_branch_ids_for_day(
        request.scope.organization,
        queryset.values_list('user__branch_id', flat=True).distinct(),
        day,
    )
    if off_branches:
        queryset = queryset.exclude(user__branch_id__in=off_branches)
    if request.GET.get('format') in ('csv', 'xlsx', 'print'):
        return export_response(request, 'Missing Daily Reports', ['Employee', 'Branch', 'Date'], ([row.user.get_full_name() or row.user.username, row.user.branch.name, day] for row in queryset))
    return paginate(request, queryset, lambda row: {'id': row.pk, 'employee_name': row.user.get_full_name() or row.user.username, 'branch_name': row.user.branch.name, 'date': day})
