"""Leave Types, Policy/Approver Assignments, Working-Day Calculator, Balances & Ledger APIs."""
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .leave_engine import calculate_leave_days, resolve_effective_policy
from .leave_ledger import (
    ConcurrencyConflictError,
    InsufficientBalanceError,
    LeaveLedgerError,
    initialize_or_accrue_balances,
    record_historical_leave,
    record_ledger_transaction,
)
from .leave_requests import (
    LeaveRequestError,
    attach_validated_files,
    can_review_leave_request,
    perform_leave_action,
    resubmit_leave_request,
    submit_leave_request,
    validate_uploaded_files,
)
from .models import (
    Branch,
    Employee,
    LeaveAttachment,
    LeaveBalance,
    LeaveEvent,
    LeaveLedgerEntry,
    LeavePolicyAssignment,
    LeaveRequest,
    LeaveType,
    User,
    WEEKDAY_CODES,
)
from .workspace_api import InvalidRequest, body, endpoint, integer, paginate
from .workspace_exports import export_response


def _user_summary(user):
    if not user:
        return None
    return {
        'id': user.pk,
        'name': user.get_full_name() or user.username,
        'username': user.username,
    }


def _parse_date_value(value, label, required=False):
    if value in (None, ''):
        if required:
            raise InvalidRequest(f'{label} is required.')
        return None
    if not isinstance(value, str):
        raise InvalidRequest(f'Provide a valid {label} in YYYY-MM-DD format.')
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise InvalidRequest(f'Use YYYY-MM-DD format for {label}.') from None


def _parse_decimal(value, label, required=False, minimum=Decimal('0.00'), allow_zero=True):
    if value in (None, ''):
        if required:
            raise InvalidRequest(f'{label} is required.')
        return None
    try:
        num = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise InvalidRequest(f'Enter a valid number for {label}.') from None
    if num < minimum or (not allow_zero and num == Decimal('0')):
        raise InvalidRequest(f'Invalid value for {label}.')
    return num.quantize(Decimal('0.01'))


def _parse_int(value, label, required=False, minimum=0, maximum=3650):
    if value in (None, ''):
        if required:
            raise InvalidRequest(f'{label} is required.')
        return None
    if isinstance(value, bool):
        raise InvalidRequest(f'Invalid {label}.')
    try:
        num = int(value)
    except (ValueError, TypeError):
        raise InvalidRequest(f'Invalid {label}.') from None
    if num < minimum or num > maximum:
        raise InvalidRequest(f'{label} must be between {minimum} and {maximum}.')
    return num


def _parse_bool(value, label, default=None):
    if value is None:
        return default
    if not isinstance(value, bool):
        raise InvalidRequest(f'{label} must be true or false.')
    return value


def _parse_optional_bool(value, label):
    if value in (None, ''):
        return None
    if not isinstance(value, bool):
        raise InvalidRequest(f'{label} must be true, false, or null.')
    return value


def _parse_weekly_off_override(value):
    if value is None:
        return None
    if not isinstance(value, list):
        raise InvalidRequest('Weekly off days override must be a list of weekday codes or null.')
    invalid = [d for d in value if not isinstance(d, str) or d not in WEEKDAY_CODES]
    if invalid:
        raise InvalidRequest('Use canonical weekday codes (sun, mon, tue, wed, thu, fri, sat).')
    seen = set(value)
    return [d for d in WEEKDAY_CODES if d in seen]


def serialize_leave_type(row):
    return {
        'id': row.pk,
        'name': row.name,
        'code': row.code,
        'description': row.description,
        'is_paid': row.is_paid,
        'allocation_mode': row.allocation_mode,
        'annual_quota': str(row.annual_quota),
        'monthly_accrual_rate': str(row.monthly_accrual_rate) if row.monthly_accrual_rate is not None else None,
        'prorate_on_join': row.prorate_on_join,
        'prorate_on_exit': row.prorate_on_exit,
        'probation_days': row.probation_days,
        'allow_during_probation': row.allow_during_probation,
        'carry_forward_limit': str(row.carry_forward_limit),
        'carry_forward_expiry_months': row.carry_forward_expiry_months,
        'allow_negative_balance': row.allow_negative_balance,
        'max_negative_balance': str(row.max_negative_balance),
        'advance_notice_days': row.advance_notice_days,
        'max_consecutive_days': str(row.max_consecutive_days) if row.max_consecutive_days is not None else None,
        'requires_attachment': row.requires_attachment,
        'attachment_required_after_days': str(row.attachment_required_after_days) if row.attachment_required_after_days is not None else None,
        'allow_half_day': row.allow_half_day,
        'count_intervening_non_working_days': row.count_intervening_non_working_days,
        'is_active': row.is_active,
        'created_at': row.created_at.isoformat(),
        'updated_at': row.updated_at.isoformat(),
        'created_by': _user_summary(row.created_by),
        'updated_by': _user_summary(row.updated_by),
    }


def serialize_assignment(row):
    return {
        'id': row.pk,
        'scope_type': 'employee' if row.employee_id else 'branch',
        'branch': {'id': row.branch_id, 'name': row.branch.name} if row.branch_id else None,
        'employee': {
            'id': row.employee_id,
            'name': str(row.employee),
            'user_id': row.employee.user_id,
            'branch_id': row.employee.user.branch_id,
            'branch_name': row.employee.user.branch.name,
        } if row.employee_id else None,
        'leave_type': {
            'id': row.leave_type_id,
            'name': row.leave_type.name,
            'code': row.leave_type.code,
        } if row.leave_type_id else None,
        'effective_from': row.effective_from.isoformat() if row.effective_from else None,
        'effective_to': row.effective_to.isoformat() if row.effective_to else None,
        'annual_quota_override': str(row.annual_quota_override) if row.annual_quota_override is not None else None,
        'allocation_mode_override': row.allocation_mode_override,
        'monthly_accrual_rate_override': str(row.monthly_accrual_rate_override) if row.monthly_accrual_rate_override is not None else None,
        'prorate_on_join_override': row.prorate_on_join_override,
        'prorate_on_exit_override': row.prorate_on_exit_override,
        'probation_days_override': row.probation_days_override,
        'allow_during_probation_override': row.allow_during_probation_override,
        'carry_forward_limit_override': str(row.carry_forward_limit_override) if row.carry_forward_limit_override is not None else None,
        'carry_forward_expiry_months_override': row.carry_forward_expiry_months_override,
        'allow_negative_balance_override': row.allow_negative_balance_override,
        'max_negative_balance_override': str(row.max_negative_balance_override) if row.max_negative_balance_override is not None else None,
        'advance_notice_days_override': row.advance_notice_days_override,
        'max_consecutive_days_override': str(row.max_consecutive_days_override) if row.max_consecutive_days_override is not None else None,
        'requires_attachment_override': row.requires_attachment_override,
        'attachment_required_after_days_override': str(row.attachment_required_after_days_override) if row.attachment_required_after_days_override is not None else None,
        'allow_half_day_override': row.allow_half_day_override,
        'count_intervening_non_working_days_override': row.count_intervening_non_working_days_override,
        'weekly_off_days_override': row.weekly_off_days_override,
        'primary_approver': _user_summary(row.primary_approver),
        'alternative_approver': _user_summary(row.alternative_approver),
        'is_active': row.is_active,
        'created_at': row.created_at.isoformat(),
        'updated_at': row.updated_at.isoformat(),
    }


def _apply_leave_type_payload(row, data, organization):
    if 'name' in data or not row.pk:
        name = data.get('name', '')
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
            raise InvalidRequest('Enter a leave type name of 1-100 characters.', {'name': ['Enter a leave type name of 1-100 characters.']})
        row.name = name.strip()

    if 'code' in data or not row.pk:
        code = data.get('code', '')
        if not isinstance(code, str) or not code.strip() or len(code.strip()) > 30:
            raise InvalidRequest('Enter a leave type code of 1-30 characters.', {'code': ['Enter a leave type code of 1-30 characters.']})
        row.code = code.strip().upper()

    if 'description' in data:
        desc = data['description'] or ''
        if not isinstance(desc, str) or len(desc) > 500:
            raise InvalidRequest('Description must be 500 characters or fewer.')
        row.description = desc.strip()

    if 'is_paid' in data:
        row.is_paid = _parse_bool(data['is_paid'], 'is_paid')
    if 'allocation_mode' in data:
        mode = data['allocation_mode']
        if mode not in ('opening', 'monthly_accrual'):
            raise InvalidRequest('Allocation mode must be opening or monthly_accrual.')
        row.allocation_mode = mode
    if 'annual_quota' in data:
        row.annual_quota = _parse_decimal(data['annual_quota'], 'Annual quota', required=True)
    if 'monthly_accrual_rate' in data:
        row.monthly_accrual_rate = _parse_decimal(data['monthly_accrual_rate'], 'Monthly accrual rate')
    if 'prorate_on_join' in data:
        row.prorate_on_join = _parse_bool(data['prorate_on_join'], 'prorate_on_join')
    if 'prorate_on_exit' in data:
        row.prorate_on_exit = _parse_bool(data['prorate_on_exit'], 'prorate_on_exit')
    if 'probation_days' in data:
        row.probation_days = _parse_int(data['probation_days'], 'Probation days', required=True, minimum=0, maximum=1095)
    if 'allow_during_probation' in data:
        row.allow_during_probation = _parse_bool(data['allow_during_probation'], 'allow_during_probation')
    if 'carry_forward_limit' in data:
        row.carry_forward_limit = _parse_decimal(data['carry_forward_limit'], 'Carry-forward limit', required=True)
    if 'carry_forward_expiry_months' in data:
        row.carry_forward_expiry_months = _parse_int(data['carry_forward_expiry_months'], 'Carry-forward expiry months', minimum=1, maximum=36)
    if 'allow_negative_balance' in data:
        row.allow_negative_balance = _parse_bool(data['allow_negative_balance'], 'allow_negative_balance')
    if 'max_negative_balance' in data:
        row.max_negative_balance = _parse_decimal(data['max_negative_balance'], 'Negative balance limit', required=True)
    if 'advance_notice_days' in data:
        row.advance_notice_days = _parse_int(data['advance_notice_days'], 'Advance notice days', required=True, minimum=0, maximum=365)
    if 'max_consecutive_days' in data:
        row.max_consecutive_days = _parse_decimal(data['max_consecutive_days'], 'Maximum consecutive days', allow_zero=False)
    if 'requires_attachment' in data:
        row.requires_attachment = _parse_bool(data['requires_attachment'], 'requires_attachment')
    if 'attachment_required_after_days' in data:
        row.attachment_required_after_days = _parse_decimal(data['attachment_required_after_days'], 'Attachment day threshold')
    if 'allow_half_day' in data:
        row.allow_half_day = _parse_bool(data['allow_half_day'], 'allow_half_day')
    if 'count_intervening_non_working_days' in data:
        row.count_intervening_non_working_days = _parse_bool(data['count_intervening_non_working_days'], 'count_intervening_non_working_days')
    if 'is_active' in data:
        row.is_active = _parse_bool(data['is_active'], 'is_active')

    dup_name = LeaveType.objects.filter(organization=organization, name__iexact=row.name)
    dup_code = LeaveType.objects.filter(organization=organization, code__iexact=row.code)
    if row.pk:
        dup_name = dup_name.exclude(pk=row.pk)
        dup_code = dup_code.exclude(pk=row.pk)
    if dup_name.exists():
        raise InvalidRequest('A leave type with this name already exists.', {'name': ['A leave type with this name already exists.']})
    if dup_code.exists():
        raise InvalidRequest('A leave type with this code already exists.', {'code': ['A leave type with this code already exists.']})


@endpoint(['GET', 'POST'])
def leave_types(request):
    scope = request.scope
    if request.method == 'GET':
        qs = LeaveType.objects.filter(organization=scope.organization).select_related('created_by', 'updated_by')
        status_filter = request.GET.get('status')
        if status_filter and status_filter != 'all':
            if status_filter not in ('active', 'inactive'):
                raise InvalidRequest('Invalid leave type status filter.')
            qs = qs.filter(is_active=(status_filter == 'active'))
        is_paid = request.GET.get('is_paid')
        if is_paid and is_paid != 'all':
            if is_paid not in ('true', 'false'):
                raise InvalidRequest('Invalid paid filter.')
            qs = qs.filter(is_paid=(is_paid == 'true'))
        search = request.GET.get('search', '').strip()
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(code__icontains=search) | Q(description__icontains=search))

        if request.GET.get('format') in ('csv', 'xlsx', 'print'):
            return export_response(
                request,
                'Leave Types',
                ['Name', 'Code', 'Paid', 'Allocation Mode', 'Annual Quota', 'Half Day', 'Carry Forward', 'Status'],
                (
                    [
                        r.name, r.code, 'Paid' if r.is_paid else 'Unpaid', r.allocation_mode,
                        r.annual_quota, 'Yes' if r.allow_half_day else 'No', r.carry_forward_limit,
                        'Active' if r.is_active else 'Inactive',
                    ]
                    for r in qs
                ),
            )
        return paginate(request, qs, serialize_leave_type)

    scope.require_permission('manage_leave', organization=True)
    data = body(request)
    row = LeaveType(organization=scope.organization, created_by=request.user, updated_by=request.user)
    _apply_leave_type_payload(row, data, scope.organization)
    with transaction.atomic():
        row.full_clean()
        row.save()
    return JsonResponse(serialize_leave_type(row), status=201)


@endpoint(['GET', 'PATCH', 'DELETE'])
def leave_type_detail(request, pk):
    scope = request.scope
    row = get_object_or_404(
        LeaveType.objects.filter(organization=scope.organization).select_related('created_by', 'updated_by'),
        pk=pk,
    )
    if request.method == 'GET':
        return JsonResponse(serialize_leave_type(row))

    scope.require_permission('manage_leave', organization=True)
    if request.method == 'DELETE':
        if row.assignments.exists():
            raise InvalidRequest('Remove or reassign policy overrides referencing this leave type before deleting it, or deactivate it instead.')
        with transaction.atomic():
            row.delete()
        return JsonResponse({'deleted': True, 'id': pk})

    data = body(request)
    _apply_leave_type_payload(row, data, scope.organization)
    row.updated_by = request.user
    with transaction.atomic():
        row.full_clean()
        row.save()
    return JsonResponse(serialize_leave_type(row))


def _visible_assignments(scope):
    qs = LeavePolicyAssignment.objects.filter(organization=scope.organization).select_related(
        'branch', 'employee__user__branch', 'leave_type', 'primary_approver', 'alternative_approver'
    )
    if scope.has_permission('manage_leave', organization=True):
        return qs
    if scope.has_permission('manage_leave'):
        return qs.filter(Q(branch__in=scope.branches) | Q(employee__user__branch__in=scope.branches))
    return qs.filter(Q(branch=scope.branch) | Q(employee__user=scope.user))


def _resolve_approver(scope, raw_id, field_label, employee=None):
    if raw_id in (None, ''):
        return None
    uid = integer(raw_id, field_label)
    approver = get_object_or_404(
        User.objects.filter(is_active=True).filter(
            Q(pk=scope.organization.owner_id)
            | Q(branch__organization=scope.organization, branch__status__iexact='Active')
        ),
        pk=uid,
    )
    if employee and approver.pk == employee.user_id:
        raise InvalidRequest(
            'An employee cannot be assigned as their own leave approver.',
            {field_label: ['An employee cannot be assigned as their own leave approver.']},
        )
    return approver


def _apply_assignment_payload(row, data, scope):
    branch_val = data.get('branch') if 'branch' in data else (row.branch_id if row.pk else None)
    employee_val = data.get('employee') if 'employee' in data else (row.employee_id if row.pk else None)

    if 'branch' in data and data.get('branch') not in (None, ''):
        employee_val = None
    elif 'employee' in data and data.get('employee') not in (None, ''):
        branch_val = None

    has_branch = branch_val not in (None, '')
    has_employee = employee_val not in (None, '')
    if has_branch == has_employee:
        raise InvalidRequest('Choose either a branch or an employee for this policy assignment.')

    if has_branch:
        row.branch = get_object_or_404(scope.branches, pk=integer(branch_val, 'branch'))
        row.employee = None
    else:
        row.employee = get_object_or_404(scope.employees, pk=integer(employee_val, 'employee'))
        row.branch = None

    if 'leave_type' in data:
        lt_id = data['leave_type']
        row.leave_type = (
            get_object_or_404(LeaveType.objects.filter(organization=scope.organization), pk=integer(lt_id, 'leave_type'))
            if lt_id not in (None, '', 'all')
            else None
        )

    if 'effective_from' in data:
        row.effective_from = _parse_date_value(data['effective_from'], 'Effective from')
    if 'effective_to' in data:
        row.effective_to = _parse_date_value(data['effective_to'], 'Effective to')

    if 'allocation_mode_override' in data:
        mode = data['allocation_mode_override'] or ''
        if mode and mode not in ('opening', 'monthly_accrual'):
            raise InvalidRequest('Allocation mode override must be opening, monthly_accrual, or blank.')
        row.allocation_mode_override = mode

    for field_name, label, allow_zero in [
        ('annual_quota_override', 'Annual quota override', True),
        ('monthly_accrual_rate_override', 'Monthly accrual rate override', True),
        ('carry_forward_limit_override', 'Carry-forward limit override', True),
        ('max_negative_balance_override', 'Negative balance limit override', True),
        ('max_consecutive_days_override', 'Maximum consecutive days override', False),
        ('attachment_required_after_days_override', 'Attachment day threshold override', True),
    ]:
        if field_name in data:
            setattr(row, field_name, _parse_decimal(data[field_name], label, allow_zero=allow_zero))

    for field_name, label, max_v in [
        ('probation_days_override', 'Probation days override', 1095),
        ('carry_forward_expiry_months_override', 'Carry-forward expiry months override', 36),
        ('advance_notice_days_override', 'Advance notice days override', 365),
    ]:
        if field_name in data:
            min_v = 1 if 'expiry' in field_name else 0
            setattr(row, field_name, _parse_int(data[field_name], label, minimum=min_v, maximum=max_v))

    for field_name in (
        'prorate_on_join_override',
        'prorate_on_exit_override',
        'allow_during_probation_override',
        'allow_negative_balance_override',
        'requires_attachment_override',
        'allow_half_day_override',
        'count_intervening_non_working_days_override',
    ):
        if field_name in data:
            setattr(row, field_name, _parse_optional_bool(data[field_name], field_name))

    if 'weekly_off_days_override' in data:
        row.weekly_off_days_override = _parse_weekly_off_override(data['weekly_off_days_override'])

    if 'primary_approver' in data:
        row.primary_approver = _resolve_approver(scope, data['primary_approver'], 'primary_approver', employee=row.employee)
    elif row.employee and row.primary_approver_id == row.employee.user_id:
        raise InvalidRequest('An employee cannot be assigned as their own leave approver.')

    if 'alternative_approver' in data:
        row.alternative_approver = _resolve_approver(scope, data['alternative_approver'], 'alternative_approver', employee=row.employee)
    elif row.employee and row.alternative_approver_id == row.employee.user_id:
        raise InvalidRequest('An employee cannot be assigned as their own leave approver.')

    if row.primary_approver_id and row.alternative_approver_id and row.primary_approver_id == row.alternative_approver_id:
        raise InvalidRequest(
            'Alternative approver must differ from the primary approver.',
            {'alternative_approver': ['Alternative approver must differ from the primary approver.']},
        )

    if 'is_active' in data:
        row.is_active = _parse_bool(data['is_active'], 'is_active')


@endpoint(['GET', 'POST'])
def policy_assignments(request):
    scope = request.scope
    if request.method == 'GET':
        qs = _visible_assignments(scope)
        scope_type = request.GET.get('scope_type')
        if scope_type == 'branch':
            qs = qs.filter(branch__isnull=False)
        elif scope_type == 'employee':
            qs = qs.filter(employee__isnull=False)
        elif scope_type and scope_type != 'all':
            raise InvalidRequest('Invalid scope_type filter.')

        branch_filter = request.GET.get('branch')
        if branch_filter and branch_filter != 'all':
            b_id = integer(branch_filter, 'branch')
            get_object_or_404(scope.branches, pk=b_id)
            qs = qs.filter(Q(branch_id=b_id) | Q(employee__user__branch_id=b_id))

        emp_filter = request.GET.get('employee')
        if emp_filter and emp_filter != 'all':
            qs = qs.filter(employee_id=integer(emp_filter, 'employee'))

        lt_filter = request.GET.get('leave_type')
        if lt_filter and lt_filter != 'all':
            if lt_filter == 'none':
                qs = qs.filter(leave_type__isnull=True)
            else:
                qs = qs.filter(leave_type_id=integer(lt_filter, 'leave_type'))

        status_filter = request.GET.get('status')
        if status_filter and status_filter != 'all':
            if status_filter not in ('active', 'inactive'):
                raise InvalidRequest('Invalid status filter.')
            qs = qs.filter(is_active=(status_filter == 'active'))

        return paginate(request, qs, serialize_assignment)

    scope.require_permission('manage_leave')
    data = body(request)
    row = LeavePolicyAssignment(
        organization=scope.organization,
        created_by=request.user,
        updated_by=request.user,
    )
    _apply_assignment_payload(row, data, scope)
    with transaction.atomic():
        row.full_clean()
        row.save()
    return JsonResponse(serialize_assignment(row), status=201)


@endpoint(['GET', 'PATCH', 'DELETE'])
def policy_assignment_detail(request, pk):
    scope = request.scope
    row = get_object_or_404(_visible_assignments(scope), pk=pk)
    if request.method == 'GET':
        return JsonResponse(serialize_assignment(row))

    scope.require_permission('manage_leave')
    if not scope.has_permission('manage_leave', organization=True):
        target_branch_id = row.branch_id if row.branch_id else row.employee.user.branch_id
        if target_branch_id != scope.branch_id:
            raise PermissionDenied

    if request.method == 'DELETE':
        with transaction.atomic():
            row.delete()
        return JsonResponse({'deleted': True, 'id': pk})

    data = body(request)
    _apply_assignment_payload(row, data, scope)
    row.updated_by = request.user
    with transaction.atomic():
        row.full_clean()
        row.save()
    return JsonResponse(serialize_assignment(row))


@endpoint(['GET'])
def leave_options(request):
    scope = request.scope
    approvers_qs = (
        User.objects.filter(is_active=True)
        .filter(
            Q(pk=scope.organization.owner_id)
            | Q(branch__organization=scope.organization, branch__status__iexact='Active')
        )
        .select_related('branch', 'role')
        .order_by('first_name', 'last_name', 'username')
    )
    approvers = [
        {
            'id': u.pk,
            'name': u.get_full_name() or u.username,
            'username': u.username,
            'branch_id': u.branch_id,
            'branch_name': u.branch.name if u.branch_id else 'Organization',
            'role_name': u.role.name if u.role_id else ('Organization Owner' if u.pk == scope.organization.owner_id else ''),
        }
        for u in approvers_qs
    ]
    types_qs = LeaveType.objects.filter(organization=scope.organization, is_active=True).order_by('name', 'pk')
    own_emp = scope.employees.filter(user=request.user).first()
    can_review_leaves = scope.has_permission('manage_leave') or LeavePolicyAssignment.objects.filter(
        organization=scope.organization, is_active=True
    ).filter(Q(primary_approver=request.user) | Q(alternative_approver=request.user)).exists() or LeaveRequest.objects.filter(
        organization=scope.organization
    ).filter(Q(assigned_approver=request.user) | Q(delegated_approver=request.user)).exists()
    departments = sorted(
        {
            dept.strip()
            for dept in scope.employees.exclude(department='').values_list('department', flat=True)
            if dept and dept.strip()
        }
    )
    return JsonResponse({
        'permissions': {
            'can_manage_types': scope.has_permission('manage_leave', organization=True),
            'can_manage_assignments': scope.has_permission('manage_leave'),
            'can_manage_org': scope.has_permission('manage_leave', organization=True),
            'can_manage_balances': scope.has_permission('manage_leave'),
            'can_review_leaves': can_review_leaves,
            'can_apply_leave': own_emp is not None,
            'self_employee_id': own_emp.pk if own_emp else None,
        },
        'leave_types': [serialize_leave_type(t) for t in types_qs],
        'approvers': approvers,
        'branches': list(scope.branches.order_by('name', 'pk').values('id', 'name', 'status')),
        'departments': departments,
        'employees': [
            {
                'id': e.pk,
                'employee_code': e.employee_code,
                'name': e.user.get_full_name() or e.user.username,
                'user_id': e.user_id,
                'branch_id': e.user.branch_id,
                'branch_name': e.user.branch.name,
                'department': e.department,
                'joined_on': e.joined_on.isoformat() if e.joined_on else None,
                'status': 'Active' if e.user.is_active else 'Inactive',
            }
            for e in scope.employees.order_by('user__first_name', 'pk')
        ],
    })


@endpoint(['POST'])
def calculate_preview(request):
    scope = request.scope
    data = body(request)
    lt_id = integer(data.get('leave_type'), 'leave_type')
    leave_type = get_object_or_404(LeaveType.objects.filter(organization=scope.organization), pk=lt_id)

    start_date = _parse_date_value(data.get('start_date'), 'start date', required=True)
    end_date = _parse_date_value(data.get('end_date'), 'end date', required=True)
    duration_type = data.get('duration_type', 'full')
    as_of_date = _parse_date_value(data.get('as_of_date'), 'as_of_date') or timezone.localdate()
    exit_on = _parse_date_value(data.get('exit_on'), 'exit_on')

    employee = None
    branch = None

    raw_emp = data.get('employee')
    raw_branch = data.get('branch')
    if not scope.has_permission('manage_leave'):
        own_emp = scope.employees.filter(user=request.user).first()
        if raw_emp not in (None, ''):
            emp_id = integer(raw_emp, 'employee')
            if not own_emp or emp_id != own_emp.pk:
                raise PermissionDenied
            employee = own_emp
        else:
            employee = own_emp
        if raw_branch not in (None, '', 'all'):
            b_id = integer(raw_branch, 'branch')
            if b_id != scope.branch_id:
                raise PermissionDenied
        branch = scope.branch
    else:
        if raw_emp not in (None, ''):
            employee = get_object_or_404(scope.employees, pk=integer(raw_emp, 'employee'))
        if raw_branch not in (None, '', 'all'):
            branch = get_object_or_404(scope.branches, pk=integer(raw_branch, 'branch'))
            if employee and employee.user.branch_id != branch.pk:
                raise InvalidRequest('Selected employee does not belong to the selected branch.')
        elif employee is None and not scope.has_permission('manage_leave', organization=True):
            branch = scope.branch

    try:
        result = calculate_leave_days(
            scope.organization,
            leave_type,
            start_date=start_date,
            end_date=end_date,
            duration_type=duration_type,
            employee=employee,
            branch=branch,
            as_of_date=as_of_date,
            exit_on=exit_on,
        )
    except ValueError as error:
        raise InvalidRequest(str(error)) from None

    return JsonResponse(result)


def _resolve_scoped_employee(scope, raw_id, field_label='employee_id'):
    emp_id = integer(raw_id, field_label)
    emp = scope.employees.filter(pk=emp_id).first()
    if emp is not None:
        return emp
    if Employee.objects.filter(pk=emp_id, user__branch__organization=scope.organization).exists():
        raise PermissionDenied
    get_object_or_404(scope.employees, pk=emp_id)


def _resolve_scoped_branch(scope, raw_id):
    b_id = integer(raw_id, 'branch')
    branch = scope.branches.filter(pk=b_id).first()
    if branch is not None:
        return branch
    if Branch.objects.filter(pk=b_id, organization=scope.organization).exists():
        raise PermissionDenied
    get_object_or_404(scope.branches, pk=b_id)


def _serialize_balance(row, policy=None):
    if policy is None:
        policy = resolve_effective_policy(
            row.organization,
            row.leave_type,
            employee=row.employee,
            as_of_date=date(row.leave_year, 1, 1),
        )
    user = row.employee.user
    return {
        'id': row.pk,
        'leave_year': row.leave_year,
        'employee': {
            'id': row.employee_id,
            'employee_code': row.employee.employee_code,
            'name': user.get_full_name() or user.username,
            'user_id': user.pk,
            'branch_id': user.branch_id,
            'branch_name': user.branch.name,
            'department': row.employee.department,
            'status': 'Active' if user.is_active else 'Inactive',
        },
        'leave_type': {
            'id': row.leave_type_id,
            'name': row.leave_type.name,
            'code': row.leave_type.code,
            'is_paid': row.leave_type.is_paid,
            'allocation_mode': policy['allocation_mode'],
            'allow_negative_balance': policy['allow_negative_balance'],
            'max_negative_balance': str(policy['max_negative_balance']),
        },
        'opening_balance': str(row.opening_balance),
        'accrued': str(row.accrued),
        'carried_forward': str(row.carried_forward),
        'adjusted': str(row.adjusted),
        'used': str(row.used),
        'pending': str(row.pending),
        'expired': str(row.expired),
        'available_balance': str(row.available_balance),
        'version': row.version,
        'updated_at': row.updated_at.isoformat(),
    }


def _serialize_ledger_entry(row):
    user = row.employee.user
    return {
        'id': row.pk,
        'leave_year': row.leave_year,
        'employee': {
            'id': row.employee_id,
            'employee_code': row.employee.employee_code,
            'name': user.get_full_name() or user.username,
            'branch_id': user.branch_id,
            'branch_name': user.branch.name,
            'department': row.employee.department,
        },
        'leave_type': {
            'id': row.leave_type_id,
            'name': row.leave_type.name,
            'code': row.leave_type.code,
        },
        'transaction_type': row.transaction_type,
        'transaction_type_label': row.get_transaction_type_display(),
        'amount': str(row.amount),
        'balance_after': str(row.balance_after),
        'reference_code': row.reference_code,
        'is_historical': row.is_historical,
        'historical_start_date': row.historical_start_date.isoformat() if row.historical_start_date else None,
        'historical_end_date': row.historical_end_date.isoformat() if row.historical_end_date else None,
        'reason': row.reason,
        'created_by': _user_summary(row.created_by),
        'created_at': row.created_at.isoformat(),
    }


def _scope_leave_queryset(request, qs):
    scope = request.scope
    qs = qs.filter(organization=scope.organization)
    if not scope.has_permission('manage_leave'):
        qs = qs.filter(employee__user=request.user)
    elif not scope.owner:
        qs = qs.filter(employee__user__branch__in=scope.branches)

    emp_filter = request.GET.get('employee')
    if emp_filter and emp_filter != 'all':
        emp_id = integer(emp_filter, 'employee')
        if not scope.has_permission('manage_leave'):
            own_emp = scope.employees.filter(user=request.user).first()
            if not own_emp or emp_id != own_emp.pk:
                raise PermissionDenied
        else:
            _resolve_scoped_employee(scope, emp_id, 'employee')
        qs = qs.filter(employee_id=emp_id)

    branch_filter = request.GET.get('branch')
    if branch_filter and branch_filter != 'all':
        b_id = integer(branch_filter, 'branch')
        if not scope.has_permission('manage_leave'):
            if b_id != scope.branch_id:
                raise PermissionDenied
        else:
            _resolve_scoped_branch(scope, b_id)
        qs = qs.filter(employee__user__branch_id=b_id)

    dept_filter = request.GET.get('department', '').strip()
    if dept_filter and dept_filter != 'all':
        qs = qs.filter(employee__department__iexact=dept_filter)

    lt_filter = request.GET.get('leave_type')
    if lt_filter and lt_filter != 'all':
        lt_id = integer(lt_filter, 'leave_type')
        get_object_or_404(LeaveType.objects.filter(organization=scope.organization), pk=lt_id)
        qs = qs.filter(leave_type_id=lt_id)

    year_filter = request.GET.get('year')
    if year_filter and year_filter != 'all':
        qs = qs.filter(leave_year=integer(year_filter, 'year', minimum=2000, maximum=2100))

    search = request.GET.get('search', '').strip()
    if search:
        qs = qs.filter(
            Q(employee__user__first_name__icontains=search)
            | Q(employee__user__last_name__icontains=search)
            | Q(employee__user__username__icontains=search)
            | Q(employee__employee_code__icontains=search)
            | Q(employee__department__icontains=search)
            | Q(leave_type__name__icontains=search)
            | Q(leave_type__code__icontains=search)
        )
    return qs


def _ledger_error_response(error):
    if isinstance(error, ConcurrencyConflictError):
        return JsonResponse({'error': error.message, 'fields': error.fields}, status=409)
    raise InvalidRequest(error.message, error.fields)


@endpoint(['GET'])
def leave_balances(request):
    qs = LeaveBalance.objects.select_related(
        'organization',
        'employee__user__branch',
        'employee__designation',
        'leave_type',
    )
    qs = _scope_leave_queryset(request, qs)
    if request.GET.get('has_pending') == 'true':
        qs = qs.filter(pending__gt=0)

    if request.GET.get('format') in ('csv', 'xlsx', 'print'):
        return export_response(
            request,
            'Leave Balances',
            [
                'Year', 'Employee', 'Code', 'Branch', 'Department', 'Leave Type',
                'Opening', 'Accrued', 'Carried Forward', 'Adjusted', 'Used', 'Pending', 'Expired', 'Available',
            ],
            (
                [
                    r.leave_year,
                    r.employee.user.get_full_name() or r.employee.user.username,
                    r.employee.employee_code,
                    r.employee.user.branch.name,
                    r.employee.department,
                    f'{r.leave_type.name} ({r.leave_type.code})',
                    r.opening_balance,
                    r.accrued,
                    r.carried_forward,
                    r.adjusted,
                    r.used,
                    r.pending,
                    r.expired,
                    r.available_balance,
                ]
                for r in qs
            ),
        )
    return paginate(request, qs, _serialize_balance)


@endpoint(['POST'])
def adjust_balance(request):
    scope = request.scope
    scope.require_permission('manage_leave')
    data = body(request)

    raw_emp = data.get('employee_id') if data.get('employee_id') not in (None, '') else data.get('employee')
    raw_lt = data.get('leave_type_id') if data.get('leave_type_id') not in (None, '') else data.get('leave_type')
    if raw_emp in (None, ''):
        raise InvalidRequest('Select an employee.', {'employee_id': ['Employee is required.']})
    if raw_lt in (None, ''):
        raise InvalidRequest('Select a leave type.', {'leave_type_id': ['Leave type is required.']})

    employee = _resolve_scoped_employee(scope, raw_emp, 'employee_id')
    leave_type = get_object_or_404(LeaveType.objects.filter(organization=scope.organization), pk=integer(raw_lt, 'leave_type_id'))
    leave_year = _parse_int(data.get('leave_year'), 'Leave year', required=True, minimum=2000, maximum=2100)

    raw_amount = data.get('amount')
    if raw_amount in (None, ''):
        raise InvalidRequest('Adjustment amount is required.', {'amount': ['Amount is required.']})
    try:
        amount = Decimal(str(raw_amount)).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError, TypeError):
        raise InvalidRequest('Enter a valid number for adjustment amount.', {'amount': ['Enter a valid number.']}) from None

    reason = data.get('reason', '')
    if not isinstance(reason, str) or not reason.strip():
        raise InvalidRequest('Reason is required for balance adjustments.', {'reason': ['Reason is required.']})

    expected_version = _parse_int(data.get('expected_version'), 'expected_version', minimum=1, maximum=10000000)
    allow_override = _parse_bool(data.get('override_negative_balance'), 'override_negative_balance', default=False)
    ref_code = str(data.get('reference_code') or '').strip()[:80]

    try:
        balance, entry = record_ledger_transaction(
            employee,
            leave_type,
            leave_year,
            'adjustment',
            amount,
            reason,
            actor=request.user,
            reference_code=ref_code,
            expected_version=expected_version,
            allow_override_negative=allow_override,
        )
    except (ConcurrencyConflictError, InsufficientBalanceError, LeaveLedgerError) as err:
        if isinstance(err, ConcurrencyConflictError):
            return _ledger_error_response(err)
        raise InvalidRequest(err.message, err.fields) from None

    return JsonResponse({
        'balance': _serialize_balance(balance),
        'entry': _serialize_ledger_entry(entry),
    })


@endpoint(['POST'])
def allocate_balances(request):
    scope = request.scope
    scope.require_permission('manage_leave')
    data = body(request)

    mode = data.get('mode')
    if mode not in ('opening', 'monthly_accrual'):
        raise InvalidRequest('Mode must be opening or monthly_accrual.', {'mode': ['Select opening or monthly_accrual.']})
    leave_year = _parse_int(data.get('leave_year'), 'Leave year', required=True, minimum=2000, maximum=2100)
    month = None
    if mode == 'monthly_accrual':
        month = _parse_int(data.get('month'), 'Month', required=True, minimum=1, maximum=12)

    branch = None
    raw_branch = data.get('branch_id') if 'branch_id' in data else data.get('branch')
    if raw_branch not in (None, '', 'all'):
        branch = _resolve_scoped_branch(scope, raw_branch)
    elif not scope.has_permission('manage_leave', organization=True):
        branch = scope.branch

    employees = None
    raw_emp = data.get('employee_id') if data.get('employee_id') not in (None, '') else data.get('employee')
    if raw_emp not in (None, '', 'all'):
        emp = _resolve_scoped_employee(scope, raw_emp, 'employee_id')
        if branch and emp.user.branch_id != branch.pk:
            raise InvalidRequest('Selected employee does not belong to the selected branch.')
        employees = Employee.objects.filter(pk=emp.pk).select_related('user__branch', 'designation')

    leave_types = None
    raw_lt = data.get('leave_type_id') if data.get('leave_type_id') not in (None, '') else data.get('leave_type')
    if raw_lt not in (None, '', 'all'):
        lt = get_object_or_404(LeaveType.objects.filter(organization=scope.organization), pk=integer(raw_lt, 'leave_type_id'))
        leave_types = LeaveType.objects.filter(pk=lt.pk)

    try:
        summary = initialize_or_accrue_balances(
            scope.organization,
            request.user,
            mode=mode,
            leave_year=leave_year,
            month=month,
            employees=employees,
            leave_types=leave_types,
            branch=branch,
        )
    except LeaveLedgerError as err:
        raise InvalidRequest(err.message, err.fields) from None

    return JsonResponse(summary)


@endpoint(['POST'])
def record_historical(request):
    scope = request.scope
    scope.require_permission('manage_leave')
    data = body(request)

    raw_emp = data.get('employee_id') if data.get('employee_id') not in (None, '') else data.get('employee')
    raw_lt = data.get('leave_type_id') if data.get('leave_type_id') not in (None, '') else data.get('leave_type')
    if raw_emp in (None, ''):
        raise InvalidRequest('Select an employee.', {'employee_id': ['Employee is required.']})
    if raw_lt in (None, ''):
        raise InvalidRequest('Select a leave type.', {'leave_type_id': ['Leave type is required.']})

    employee = _resolve_scoped_employee(scope, raw_emp, 'employee_id')
    leave_type = get_object_or_404(LeaveType.objects.filter(organization=scope.organization), pk=integer(raw_lt, 'leave_type_id'))
    start_date = _parse_date_value(data.get('start_date'), 'Start date', required=True)
    end_date = _parse_date_value(data.get('end_date'), 'End date', required=True)
    duration_type = data.get('duration_type', 'full')
    half_day_session = data.get('half_day_session', '')
    reason = data.get('reason', '')
    expected_version = _parse_int(data.get('expected_version'), 'expected_version', minimum=1, maximum=10000000)
    allow_override = _parse_bool(data.get('override_negative_balance'), 'override_negative_balance', default=False)

    try:
        result = record_historical_leave(
            employee,
            leave_type,
            start_date,
            end_date,
            duration_type=duration_type,
            half_day_session=half_day_session,
            reason=reason,
            actor=request.user,
            expected_version=expected_version,
            allow_override_negative=allow_override,
        )
    except ConcurrencyConflictError as err:
        return _ledger_error_response(err)
    except (InsufficientBalanceError, LeaveLedgerError) as err:
        raise InvalidRequest(err.message, err.fields) from None

    return JsonResponse(
        {
            'charged_days': result['charged_days'],
            'balances': [_serialize_balance(b) for b in result['balances']],
            'entries': [_serialize_ledger_entry(e) for e in result['entries']],
            'preview': result['preview'],
        },
        status=201,
    )


@endpoint(['GET'])
def leave_ledger(request):
    qs = LeaveLedgerEntry.objects.select_related(
        'organization',
        'employee__user__branch',
        'leave_type',
        'created_by',
    )
    qs = _scope_leave_queryset(request, qs)

    tx_type = request.GET.get('transaction_type')
    if tx_type and tx_type != 'all':
        valid_types = {choice[0] for choice in LeaveLedgerEntry.TRANSACTION_TYPES}
        if tx_type not in valid_types:
            raise InvalidRequest('Invalid transaction type filter.')
        qs = qs.filter(transaction_type=tx_type)

    is_hist = request.GET.get('is_historical')
    if is_hist in ('true', 'false'):
        qs = qs.filter(is_historical=(is_hist == 'true'))

    date_from = _parse_date_value(request.GET.get('date_from'), 'date_from')
    date_to = _parse_date_value(request.GET.get('date_to'), 'date_to')
    if date_from and date_to and date_from > date_to:
        raise InvalidRequest('Start date must be on or before end date.')
    if date_from:
        qs = qs.filter(created_at__gte=timezone.make_aware(datetime.combine(date_from, time.min)))
    if date_to:
        qs = qs.filter(created_at__lte=timezone.make_aware(datetime.combine(date_to, time.max)))

    if request.GET.get('format') in ('csv', 'xlsx', 'print'):
        return export_response(
            request,
            'Leave Transaction Ledger',
            [
                'Recorded At', 'Year', 'Employee', 'Branch', 'Leave Type',
                'Transaction Type', 'Amount', 'Balance After', 'Reference', 'Historical Dates', 'Reason', 'Recorded By',
            ],
            (
                [
                    timezone.localtime(r.created_at).strftime('%Y-%m-%d %H:%M'),
                    r.leave_year,
                    r.employee.user.get_full_name() or r.employee.user.username,
                    r.employee.user.branch.name,
                    f'{r.leave_type.name} ({r.leave_type.code})',
                    r.get_transaction_type_display(),
                    r.amount,
                    r.balance_after,
                    r.reference_code,
                    (
                        f'{r.historical_start_date.isoformat()} to {r.historical_end_date.isoformat()}'
                        if r.is_historical and r.historical_start_date and r.historical_end_date
                        else ''
                    ),
                    r.reason,
                    (r.created_by.get_full_name() or r.created_by.username) if r.created_by else '',
                ]
                for r in qs
            ),
        )
    return paginate(request, qs, _serialize_ledger_entry)


def _request_payload(request):
    ct = (request.content_type or '').lower()
    if 'multipart/form-data' in ct or 'application/x-www-form-urlencoded' in ct:
        files = list(request.FILES.getlist('attachments'))
        if 'file' in request.FILES:
            files.append(request.FILES['file'])
        return dict(request.POST.items()), files
    return body(request), []


def _available_request_actions(scope, row):
    actions = []
    is_requester = row.employee.user_id == scope.user.pk
    is_reviewer = can_review_leave_request(scope, row)
    is_payroll_hr = (
        scope.has_permission('manage_leave', row.branch_id)
        and not is_requester
        and scope.has_permission('manage_leave', row.branch_id)
    )
    if is_requester:
        if row.status in ('returned', 'pending'):
            actions.extend(['edit', 'withdraw'])
        if row.status == 'approved' and not row.is_payroll_finalized:
            actions.append('request_cancel')
    if is_reviewer:
        if row.status == 'pending':
            actions.extend(['approve', 'reject', 'return', 'delegate'])
        elif row.status == 'cancellation_requested':
            if not row.is_payroll_finalized:
                actions.append('approve_cancel')
            actions.extend(['reject_cancel', 'delegate'])
    if is_payroll_hr and row.status == 'approved':
        actions.append('payroll_correction' if row.is_payroll_finalized else 'mark_payroll_finalized')
    return actions


def _serialize_leave_attachment(att):
    return {
        'id': att.pk,
        'original_name': att.original_name,
        'content_type': att.content_type,
        'file_size': att.file_size,
        'uploaded_by': _user_summary(att.uploaded_by),
        'created_at': att.created_at.isoformat(),
        'download_url': f'/api/workspace/leave/attachments/{att.pk}/download/?workspace_organization={att.organization_id}',
    }


def _serialize_leave_event(ev):
    return {
        'id': ev.pk,
        'action': ev.action,
        'action_label': ev.action.replace('_', ' ').title(),
        'from_status': ev.from_status,
        'to_status': ev.to_status,
        'reason': ev.reason,
        'metadata': ev.metadata or {},
        'actor': _user_summary(ev.actor),
        'created_at': ev.created_at.isoformat(),
    }


def _serialize_leave_request(row, scope, include_details=False):
    user = row.employee.user
    payload = {
        'id': row.pk,
        'request_id': str(row.request_id),
        'leave_year': row.start_date.year,
        'employee': {
            'id': row.employee_id,
            'employee_code': row.employee.employee_code,
            'name': user.get_full_name() or user.username,
            'user_id': user.pk,
            'branch_id': row.branch_id,
            'branch_name': row.branch.name,
            'department': row.employee.department,
        },
        'branch': {'id': row.branch_id, 'name': row.branch.name},
        'leave_type': {
            'id': row.leave_type_id,
            'name': row.leave_type.name,
            'code': row.leave_type.code,
            'is_paid': row.leave_type.is_paid,
        },
        'start_date': row.start_date.isoformat(),
        'end_date': row.end_date.isoformat(),
        'duration_type': row.duration_type,
        'half_day_session': row.half_day_session,
        'calculated_days': str(row.calculated_days),
        'working_days_count': str(row.working_days_count),
        'excluded_holidays_count': row.excluded_holidays_count,
        'excluded_weekly_offs_count': row.excluded_weekly_offs_count,
        'reason': row.reason,
        'status': row.status,
        'status_label': row.get_status_display(),
        'assigned_approver': _user_summary(row.assigned_approver),
        'delegated_approver': _user_summary(row.delegated_approver),
        'reviewed_by': _user_summary(row.reviewed_by),
        'reviewed_at': row.reviewed_at.isoformat() if row.reviewed_at else None,
        'decision_reason': row.decision_reason,
        'is_payroll_finalized': row.is_payroll_finalized,
        'payroll_finalized_at': row.payroll_finalized_at.isoformat() if row.payroll_finalized_at else None,
        'payroll_finalized_by': _user_summary(row.payroll_finalized_by),
        'payroll_lock_note': row.payroll_lock_note,
        'attachments': [_serialize_leave_attachment(a) for a in row.attachments.all()],
        'available_actions': _available_request_actions(scope, row),
        'version': row.version,
        'created_at': row.created_at.isoformat(),
        'updated_at': row.updated_at.isoformat(),
    }
    if include_details:
        payload['policy_snapshot'] = row.policy_snapshot or {}
        payload['events'] = [_serialize_leave_event(e) for e in row.events.select_related('actor').all()]
        bal = LeaveBalance.objects.filter(
            organization=row.organization,
            employee=row.employee,
            leave_type=row.leave_type,
            leave_year=row.start_date.year,
        ).first()
        payload['balance_summary'] = (
            {
                'leave_year': bal.leave_year,
                'opening_balance': str(bal.opening_balance),
                'accrued': str(bal.accrued),
                'carried_forward': str(bal.carried_forward),
                'adjusted': str(bal.adjusted),
                'used': str(bal.used),
                'pending': str(bal.pending),
                'expired': str(bal.expired),
                'available_balance': str(bal.available_balance),
            }
            if bal
            else None
        )
        prior_qs = (
            LeaveRequest.objects.filter(organization=row.organization, employee=row.employee)
            .exclude(pk=row.pk)
            .select_related('leave_type')
            .order_by('-start_date', '-pk')[:5]
        )
        payload['recent_history'] = [
            {
                'id': p.pk,
                'leave_type': f'{p.leave_type.name} ({p.leave_type.code})',
                'start_date': p.start_date.isoformat(),
                'end_date': p.end_date.isoformat(),
                'calculated_days': str(p.calculated_days),
                'status': p.status,
                'status_label': p.get_status_display(),
            }
            for p in prior_qs
        ]
    return payload


def _base_leave_request_queryset(scope, view_scope='all'):
    qs = (
        LeaveRequest.objects.filter(organization=scope.organization)
        .select_related(
            'organization',
            'employee__user__branch',
            'branch',
            'leave_type',
            'assigned_approver',
            'delegated_approver',
            'reviewed_by',
            'payroll_finalized_by',
        )
        .prefetch_related('attachments__uploaded_by')
    )
    if view_scope == 'mine':
        return qs.filter(employee__user=scope.user)
    if view_scope == 'approvals':
        qs = qs.exclude(employee__user=scope.user)
        if scope.has_permission('manage_leave', organization=True):
            return qs
        if scope.has_permission('manage_leave'):
            return qs.filter(
                Q(branch__in=scope.branches)
                | Q(assigned_approver=scope.user)
                | Q(delegated_approver=scope.user)
            )
        return qs.filter(Q(assigned_approver=scope.user) | Q(delegated_approver=scope.user))

    if scope.has_permission('manage_leave', organization=True):
        return qs
    if scope.has_permission('manage_leave'):
        return qs.filter(
            Q(branch__in=scope.branches)
            | Q(employee__user=scope.user)
            | Q(assigned_approver=scope.user)
            | Q(delegated_approver=scope.user)
        )
    return qs.filter(
        Q(employee__user=scope.user)
        | Q(assigned_approver=scope.user)
        | Q(delegated_approver=scope.user)
    )


def _filtered_leave_requests(request):
    scope = request.scope
    view_scope = request.GET.get('scope', 'all')
    if view_scope not in ('all', 'mine', 'approvals'):
        raise InvalidRequest('Invalid leave request scope filter.')
    qs = _base_leave_request_queryset(scope, view_scope=view_scope)

    emp_filter = request.GET.get('employee')
    if emp_filter and emp_filter != 'all':
        emp_id = integer(emp_filter, 'employee')
        if not scope.has_permission('manage_leave'):
            own_emp = scope.employees.filter(user=request.user).first()
            is_approver_for_emp = LeaveRequest.objects.filter(
                organization=scope.organization, employee_id=emp_id
            ).filter(Q(assigned_approver=request.user) | Q(delegated_approver=request.user)).exists()
            if (not own_emp or emp_id != own_emp.pk) and not is_approver_for_emp:
                raise PermissionDenied
        else:
            _resolve_scoped_employee(scope, emp_id, 'employee')
        qs = qs.filter(employee_id=emp_id)

    branch_filter = request.GET.get('branch')
    if branch_filter and branch_filter != 'all':
        b_id = integer(branch_filter, 'branch')
        if not scope.has_permission('manage_leave'):
            if b_id != scope.branch_id:
                raise PermissionDenied
        else:
            _resolve_scoped_branch(scope, b_id)
        qs = qs.filter(branch_id=b_id)

    dept_filter = request.GET.get('department', '').strip()
    if dept_filter and dept_filter != 'all':
        qs = qs.filter(employee__department__iexact=dept_filter)

    lt_filter = request.GET.get('leave_type')
    if lt_filter and lt_filter != 'all':
        lt_id = integer(lt_filter, 'leave_type')
        get_object_or_404(LeaveType.objects.filter(organization=scope.organization), pk=lt_id)
        qs = qs.filter(leave_type_id=lt_id)

    status_filter = request.GET.get('status')
    if status_filter and status_filter != 'all':
        if status_filter == 'awaiting_review':
            qs = qs.filter(status__in=['pending', 'cancellation_requested'])
        elif status_filter == 'returned_or_rejected':
            qs = qs.filter(status__in=['returned', 'rejected'])
        else:
            valid_statuses = {s[0] for s in LeaveRequest.STATUSES}
            if status_filter not in valid_statuses:
                raise InvalidRequest('Invalid leave request status filter.')
            qs = qs.filter(status=status_filter)

    payroll_filter = request.GET.get('is_payroll_finalized')
    if payroll_filter in ('true', 'false'):
        qs = qs.filter(is_payroll_finalized=(payroll_filter == 'true'))

    year_filter = request.GET.get('year')
    if year_filter and year_filter != 'all':
        yr = integer(year_filter, 'year', minimum=2000, maximum=2100)
        qs = qs.filter(Q(start_date__year=yr) | Q(end_date__year=yr))

    date_from = _parse_date_value(request.GET.get('date_from'), 'date_from')
    date_to = _parse_date_value(request.GET.get('date_to'), 'date_to')
    if date_from and date_to and date_from > date_to:
        raise InvalidRequest('Start date must be on or before end date.')
    if date_from:
        qs = qs.filter(end_date__gte=date_from)
    if date_to:
        qs = qs.filter(start_date__lte=date_to)

    search = request.GET.get('search', '').strip()
    if search:
        qs = qs.filter(
            Q(employee__user__first_name__icontains=search)
            | Q(employee__user__last_name__icontains=search)
            | Q(employee__user__username__icontains=search)
            | Q(employee__employee_code__icontains=search)
            | Q(employee__department__icontains=search)
            | Q(leave_type__name__icontains=search)
            | Q(leave_type__code__icontains=search)
            | Q(reason__icontains=search)
        )
    return qs


def _export_leave_requests_response(request, qs):
    return export_response(
        request,
        'Leave Requests',
        [
            'ID', 'Employee', 'Code', 'Branch', 'Department', 'Leave Type',
            'Start Date', 'End Date', 'Duration', 'Days', 'Status', 'Approver', 'Reviewed By', 'Reason',
        ],
        (
            [
                r.pk,
                r.employee.user.get_full_name() or r.employee.user.username,
                r.employee.employee_code,
                r.branch.name,
                r.employee.department,
                f'{r.leave_type.name} ({r.leave_type.code})',
                r.start_date.isoformat(),
                r.end_date.isoformat(),
                f'{r.get_duration_type_display()}' + (f' ({r.get_half_day_session_display()})' if r.half_day_session else ''),
                r.calculated_days,
                r.get_status_display(),
                (r.delegated_approver or r.assigned_approver).get_full_name() if (r.delegated_approver or r.assigned_approver) else '',
                (r.reviewed_by.get_full_name() or r.reviewed_by.username) if r.reviewed_by else '',
                r.reason,
            ]
            for r in qs
        ),
    )


def _visible_leave_request_or_403_404(scope, pk):
    row = get_object_or_404(
        LeaveRequest.objects.filter(organization=scope.organization)
        .select_related(
            'organization', 'employee__user__branch', 'branch', 'leave_type',
            'assigned_approver', 'delegated_approver', 'reviewed_by', 'payroll_finalized_by',
        )
        .prefetch_related('attachments__uploaded_by'),
        pk=pk,
    )
    allowed = (
        row.employee.user_id == scope.user.pk
        or can_review_leave_request(scope, row)
    )
    if not allowed:
        raise PermissionDenied
    return row


@endpoint(['GET', 'POST'])
def leave_requests(request):
    scope = request.scope
    if request.method == 'GET':
        qs = _filtered_leave_requests(request)
        if request.GET.get('format') in ('csv', 'xlsx', 'print'):
            return _export_leave_requests_response(request, qs)
        return paginate(request, qs, lambda r: _serialize_leave_request(r, scope, include_details=False))

    data, files = _request_payload(request)
    raw_emp = data.get('employee_id') if data.get('employee_id') not in (None, '') else data.get('employee')
    own_emp = scope.employees.filter(user=request.user).first()
    if raw_emp not in (None, ''):
        emp_id = integer(raw_emp, 'employee_id')
        if own_emp and emp_id == own_emp.pk:
            employee = own_emp
        elif scope.has_permission('manage_leave'):
            employee = _resolve_scoped_employee(scope, emp_id, 'employee_id')
        else:
            raise PermissionDenied
    else:
        if own_emp is None:
            raise InvalidRequest('Your account is not linked to an active employee profile to apply for leave.')
        employee = own_emp

    raw_lt = data.get('leave_type_id') if data.get('leave_type_id') not in (None, '') else data.get('leave_type')
    if raw_lt in (None, ''):
        raise InvalidRequest('Select a leave type.', {'leave_type_id': ['Leave type is required.']})
    leave_type = get_object_or_404(LeaveType.objects.filter(organization=scope.organization), pk=integer(raw_lt, 'leave_type_id'))

    start_date = _parse_date_value(data.get('start_date'), 'Start date', required=True)
    end_date = _parse_date_value(data.get('end_date'), 'End date', required=True)
    duration_type = data.get('duration_type', 'full_day')
    half_day_session = data.get('half_day_session', '')
    reason = data.get('reason', '')
    request_id = data.get('request_id')

    try:
        row, created = submit_leave_request(
            scope.organization,
            employee,
            leave_type,
            start_date,
            end_date,
            duration_type,
            half_day_session,
            reason,
            request.user,
            request_id=request_id,
            uploaded_files=files,
        )
    except LeaveRequestError as err:
        raise InvalidRequest(err.message, err.fields) from None

    return JsonResponse(_serialize_leave_request(row, scope, include_details=True), status=201 if created else 200)


@endpoint(['GET'])
def leave_requests_export(request):
    qs = _filtered_leave_requests(request)
    fmt = request.GET.get('format') or 'csv'
    if fmt not in ('csv', 'xlsx', 'print'):
        raise InvalidRequest('Export format must be csv, xlsx, or print.')
    request.GET = request.GET.copy()
    request.GET['format'] = fmt
    return _export_leave_requests_response(request, qs)


@endpoint(['GET', 'PATCH'])
def leave_request_detail(request, pk):
    scope = request.scope
    row = _visible_leave_request_or_403_404(scope, pk)
    if request.method == 'GET':
        return JsonResponse(_serialize_leave_request(row, scope, include_details=True))

    data, files = _request_payload(request)
    raw_lt = data.get('leave_type_id') if data.get('leave_type_id') not in (None, '') else data.get('leave_type')
    leave_type = (
        get_object_or_404(LeaveType.objects.filter(organization=scope.organization), pk=integer(raw_lt, 'leave_type_id'))
        if raw_lt not in (None, '')
        else row.leave_type
    )
    start_date = _parse_date_value(data.get('start_date'), 'Start date') or row.start_date
    end_date = _parse_date_value(data.get('end_date'), 'End date') or row.end_date
    duration_type = data.get('duration_type', row.duration_type)
    half_day_session = data.get('half_day_session', row.half_day_session)
    reason = data.get('reason', row.reason)
    expected_version = _parse_int(data.get('version') if 'version' in data else data.get('expected_version'), 'version', minimum=1, maximum=10000000)

    try:
        updated = resubmit_leave_request(
            row,
            leave_type,
            start_date,
            end_date,
            duration_type,
            half_day_session,
            reason,
            request.user,
            expected_version=expected_version,
            uploaded_files=files,
        )
    except ConcurrencyConflictError as err:
        return _ledger_error_response(err)
    except LeaveRequestError as err:
        raise InvalidRequest(err.message, err.fields) from None

    return JsonResponse(_serialize_leave_request(updated, scope, include_details=True))


@endpoint(['POST'])
def leave_request_action(request, pk):
    scope = request.scope
    row = _visible_leave_request_or_403_404(scope, pk)
    data = body(request)
    action = str(data.get('action') or '').strip()
    reason = data.get('reason', '')
    expected_version = _parse_int(data.get('version') if 'version' in data else data.get('expected_version'), 'version', minimum=1, maximum=10000000)

    delegated_approver = None
    if action == 'delegate':
        raw_del = data.get('delegated_approver_id') if data.get('delegated_approver_id') not in (None, '') else data.get('delegated_approver')
        if raw_del in (None, ''):
            raise InvalidRequest('Choose a user to delegate approval to.', {'delegated_approver_id': ['Approver is required.']})
        uid = integer(raw_del, 'delegated_approver_id')
        delegated_approver = get_object_or_404(
            User.objects.filter(is_active=True).filter(
                Q(pk=scope.organization.owner_id)
                | Q(branch__organization=scope.organization, branch__status__iexact='Active')
            ),
            pk=uid,
        )

    try:
        updated = perform_leave_action(
            scope,
            row,
            action,
            reason=reason,
            expected_version=expected_version,
            delegated_approver=delegated_approver,
            adjustment_amount=data.get('adjustment_amount'),
        )
    except ConcurrencyConflictError as err:
        return _ledger_error_response(err)
    except LeaveRequestError as err:
        raise InvalidRequest(err.message, err.fields) from None

    return JsonResponse(_serialize_leave_request(updated, scope, include_details=True))


@endpoint(['POST'])
def leave_request_payroll_lock(request, pk):
    scope = request.scope
    row = _visible_leave_request_or_403_404(scope, pk)
    data = body(request)
    action = str(data.get('action') or 'mark_payroll_finalized').strip()
    if action not in ('mark_payroll_finalized', 'payroll_correction'):
        raise InvalidRequest('Action must be mark_payroll_finalized or payroll_correction.')
    reason = data.get('reason', '')
    expected_version = _parse_int(data.get('version') if 'version' in data else data.get('expected_version'), 'version', minimum=1, maximum=10000000)

    try:
        updated = perform_leave_action(
            scope,
            row,
            action,
            reason=reason,
            expected_version=expected_version,
            adjustment_amount=data.get('adjustment_amount'),
        )
    except ConcurrencyConflictError as err:
        return _ledger_error_response(err)
    except LeaveRequestError as err:
        raise InvalidRequest(err.message, err.fields) from None

    return JsonResponse(_serialize_leave_request(updated, scope, include_details=True))


@endpoint(['POST'])
def leave_request_attachments(request, pk):
    scope = request.scope
    row = _visible_leave_request_or_403_404(scope, pk)
    is_requester = row.employee.user_id == request.user.pk
    if not is_requester and not scope.has_permission('manage_leave', row.branch_id):
        raise PermissionDenied
    if row.status in ('rejected', 'cancelled'):
        raise InvalidRequest('Closed leave requests cannot receive new attachments.')

    files = list(request.FILES.getlist('attachments'))
    if 'file' in request.FILES:
        files.append(request.FILES['file'])
    if not files:
        raise InvalidRequest('Choose a PNG, JPEG, WebP, or PDF file to attach.')
    if row.attachments.count() + len(files) > 10:
        raise InvalidRequest('A leave request can hold at most 10 supporting attachments.')

    try:
        validated = validate_uploaded_files(files)
        with transaction.atomic():
            saved = attach_validated_files(row, validated, request.user)
    except LeaveRequestError as err:
        raise InvalidRequest(err.message, err.fields) from None

    return JsonResponse({'attachments': [_serialize_leave_attachment(a) for a in saved]}, status=201)


@endpoint(['GET'])
def leave_attachment_download(request, pk):
    from pathlib import Path
    scope = request.scope
    att = get_object_or_404(
        LeaveAttachment.objects.filter(organization=scope.organization).select_related('leave_request__employee__user'),
        pk=pk,
    )
    row = att.leave_request
    allowed = row.employee.user_id == scope.user.pk or can_review_leave_request(scope, row)
    if not allowed:
        raise PermissionDenied

    image_types = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp'}
    preview = request.GET.get('preview') == '1'
    suffix = Path(att.original_name).suffix.lower()
    preview_type = image_types.get(suffix) if preview else None
    if preview and suffix == '.pdf':
        preview_type = 'application/pdf'
    try:
        response = FileResponse(
            att.file.open('rb'),
            as_attachment=not bool(preview_type),
            filename=att.original_name,
            content_type=preview_type or att.content_type or 'application/octet-stream',
        )
    except FileNotFoundError:
        raise InvalidRequest('This supporting document is unavailable.') from None
    response['X-Content-Type-Options'] = 'nosniff'
    response['Content-Security-Policy'] = "default-src 'none'"
    return response


@endpoint(['GET'])
def leave_summary(request):
    scope = request.scope
    today = timezone.localdate()

    mine_qs = LeaveRequest.objects.filter(organization=scope.organization, employee__user=request.user)
    approvals_qs = _base_leave_request_queryset(scope, view_scope='approvals')
    if scope.has_permission('manage_leave'):
        visible_approved_qs = LeaveRequest.objects.filter(
            organization=scope.organization,
            branch__in=scope.branches,
            status='approved',
            start_date__lte=today,
            end_date__gte=today,
        )
    else:
        visible_approved_qs = LeaveRequest.objects.filter(
            organization=scope.organization,
            employee__user=request.user,
            status='approved',
            start_date__lte=today,
            end_date__gte=today,
        )

    approvals_pending = approvals_qs.filter(status='pending').count()
    cancellation_requests = approvals_qs.filter(status='cancellation_requested').count()
    month_start_date = today.replace(day=1)
    approved_this_month = approvals_qs.filter(status='approved', reviewed_at__date__gte=month_start_date).count()
    returned_or_rejected = approvals_qs.filter(status__in=['returned', 'rejected']).count()

    scoped_balances = LeaveBalance.objects.filter(organization=scope.organization)
    scoped_ledger = LeaveLedgerEntry.objects.filter(organization=scope.organization)
    scoped_requests = LeaveRequest.objects.filter(organization=scope.organization)
    if not scope.has_permission('manage_leave'):
        scoped_balances = scoped_balances.filter(employee__user=request.user)
        scoped_ledger = scoped_ledger.filter(employee__user=request.user)
        scoped_requests = scoped_requests.filter(employee__user=request.user)
    elif not scope.has_permission('manage_leave', organization=True):
        scoped_balances = scoped_balances.filter(employee__user__branch__in=scope.branches)
        scoped_ledger = scoped_ledger.filter(employee__user__branch__in=scope.branches)
        scoped_requests = scoped_requests.filter(branch__in=scope.branches)

    own_emp = scope.employees.filter(user=request.user).first()
    return JsonResponse({
        'today': today.isoformat(),
        'my_total': mine_qs.count(),
        'my_pending': mine_qs.filter(status__in=['pending', 'cancellation_requested']).count(),
        'my_approved': mine_qs.filter(status='approved').count(),
        'my_returned_or_rejected': mine_qs.filter(status__in=['returned', 'rejected']).count(),
        'my_approved_upcoming': mine_qs.filter(status='approved', end_date__gte=today).count(),
        'approvals_pending': approvals_pending,
        'cancellation_requests': cancellation_requests,
        'approved_this_month': approved_this_month,
        'returned_or_rejected': returned_or_rejected,
        'total_pending_queue': approvals_pending + cancellation_requests,
        'on_leave_today': visible_approved_qs.values('employee_id').distinct().count(),
        'tracked_balances_count': scoped_balances.count(),
        'pending_days_held_count': scoped_balances.filter(pending__gt=0).count(),
        'historical_entries_count': scoped_ledger.filter(is_historical=True).count(),
        'payroll_locked_count': scoped_requests.filter(is_payroll_finalized=True).count(),
        'self_employee_id': own_emp.pk if own_emp else None,
    })
