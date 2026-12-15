"""Pure Leave Policy resolution, entitlement calculation, and working-day calculator."""
import calendar
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from django.db.models import Q
from django.utils import timezone
from .models import Holiday, LeavePolicyAssignment
from .schedule_api import WEEKDAY_LABELS, resolve_effective_schedule, weekday_code_for_date

TWO_PLACES = Decimal('0.01')


def _q2(value):
    return Decimal(value).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _user_summary(user):
    if not user:
        return None
    return {
        'id': user.pk,
        'name': user.get_full_name() or user.username,
        'username': user.username,
    }


def _active_assignments(organization, leave_type, employee=None, branch=None, as_of_date=None):
    target_date = as_of_date or timezone.localdate()
    target_branch = branch or (employee.user.branch if employee else None)

    if target_branch is None and employee is None:
        return [], None

    scope_q = Q()
    if target_branch is not None:
        scope_q |= Q(branch=target_branch)
    if employee is not None:
        scope_q |= Q(employee=employee)

    type_q = Q(leave_type__isnull=True) | Q(leave_type=leave_type)
    date_q = (Q(effective_from__isnull=True) | Q(effective_from__lte=target_date)) & (
        Q(effective_to__isnull=True) | Q(effective_to__gte=target_date)
    )

    rows = list(
        LeavePolicyAssignment.objects.filter(
            organization=organization,
            is_active=True,
        )
        .filter(scope_q)
        .filter(type_q)
        .filter(date_q)
        .select_related('branch', 'employee__user', 'leave_type', 'primary_approver', 'alternative_approver')
        .order_by('effective_from', 'pk')
    )

    def precedence(row):
        # 0: branch generic, 1: branch+type, 2: employee generic, 3: employee+type
        is_emp = 2 if row.employee_id else 0
        is_specific_type = 1 if row.leave_type_id else 0
        return (is_emp + is_specific_type, row.effective_from or date.min, row.pk)

    rows.sort(key=precedence)
    return rows, target_branch


def resolve_effective_policy(organization, leave_type, employee=None, branch=None, as_of_date=None):
    """Resolve organization LeaveType defaults merged with branch and employee overrides."""
    target_date = as_of_date or timezone.localdate()
    assignments, target_branch = _active_assignments(
        organization, leave_type, employee=employee, branch=branch, as_of_date=target_date
    )

    schedule = resolve_effective_schedule(organization, branch=target_branch)
    weekly_off_days = list(schedule['weekly_off_days'])
    weekly_off_source = schedule['source']

    policy = {
        'leave_type_id': leave_type.pk,
        'leave_type_name': leave_type.name,
        'leave_type_code': leave_type.code,
        'is_paid': leave_type.is_paid,
        'allocation_mode': leave_type.allocation_mode,
        'annual_quota': _q2(leave_type.annual_quota),
        'monthly_accrual_rate': _q2(leave_type.monthly_accrual_rate) if leave_type.monthly_accrual_rate is not None else None,
        'prorate_on_join': leave_type.prorate_on_join,
        'prorate_on_exit': leave_type.prorate_on_exit,
        'probation_days': leave_type.probation_days,
        'allow_during_probation': leave_type.allow_during_probation,
        'carry_forward_limit': _q2(leave_type.carry_forward_limit),
        'carry_forward_expiry_months': leave_type.carry_forward_expiry_months,
        'allow_negative_balance': leave_type.allow_negative_balance,
        'max_negative_balance': _q2(leave_type.max_negative_balance),
        'advance_notice_days': leave_type.advance_notice_days,
        'max_consecutive_days': _q2(leave_type.max_consecutive_days) if leave_type.max_consecutive_days is not None else None,
        'requires_attachment': leave_type.requires_attachment,
        'attachment_required_after_days': _q2(leave_type.attachment_required_after_days) if leave_type.attachment_required_after_days is not None else None,
        'allow_half_day': leave_type.allow_half_day,
        'count_intervening_non_working_days': leave_type.count_intervening_non_working_days,
    }

    override_fields = [
        ('annual_quota', 'annual_quota_override', _q2),
        ('monthly_accrual_rate', 'monthly_accrual_rate_override', _q2),
        ('prorate_on_join', 'prorate_on_join_override', bool),
        ('prorate_on_exit', 'prorate_on_exit_override', bool),
        ('probation_days', 'probation_days_override', int),
        ('allow_during_probation', 'allow_during_probation_override', bool),
        ('carry_forward_limit', 'carry_forward_limit_override', _q2),
        ('carry_forward_expiry_months', 'carry_forward_expiry_months_override', int),
        ('allow_negative_balance', 'allow_negative_balance_override', bool),
        ('max_negative_balance', 'max_negative_balance_override', _q2),
        ('advance_notice_days', 'advance_notice_days_override', int),
        ('max_consecutive_days', 'max_consecutive_days_override', _q2),
        ('requires_attachment', 'requires_attachment_override', bool),
        ('attachment_required_after_days', 'attachment_required_after_days_override', _q2),
        ('allow_half_day', 'allow_half_day_override', bool),
        ('count_intervening_non_working_days', 'count_intervening_non_working_days_override', bool),
    ]

    primary_approver = None
    alternative_approver = None
    sources = []

    for row in assignments:
        sources.append({
            'id': row.pk,
            'scope': 'employee' if row.employee_id else 'branch',
            'target': str(row.employee) if row.employee_id else row.branch.name,
            'leave_type': row.leave_type.name if row.leave_type_id else 'All leave types',
        })
        if row.allocation_mode_override:
            policy['allocation_mode'] = row.allocation_mode_override
        for target_key, override_key, coerce in override_fields:
            val = getattr(row, override_key)
            if val is not None:
                policy[target_key] = coerce(val)
        if row.weekly_off_days_override is not None:
            weekly_off_days = list(row.weekly_off_days_override)
            weekly_off_source = 'employee_override'
        if row.primary_approver_id is not None:
            primary_approver = row.primary_approver
        if row.alternative_approver_id is not None:
            alternative_approver = row.alternative_approver

    # Prevent self-approval when resolving approvers for an employee
    self_user_id = employee.user_id if employee else None
    self_approval_blocked = False
    if self_user_id is not None:
        if primary_approver and primary_approver.pk == self_user_id:
            primary_approver = None
            self_approval_blocked = True
        if alternative_approver and alternative_approver.pk == self_user_id:
            alternative_approver = None
            self_approval_blocked = True
        if primary_approver is None and alternative_approver is not None:
            primary_approver = alternative_approver
            alternative_approver = None

    owner = organization.owner
    fallback_owner = owner if (owner and owner.is_active and owner.pk != self_user_id) else None

    effective_approvers = []
    for candidate in (primary_approver, alternative_approver):
        if candidate and candidate.pk not in {c['id'] for c in effective_approvers}:
            effective_approvers.append(_user_summary(candidate))
    if not effective_approvers and fallback_owner:
        effective_approvers.append(_user_summary(fallback_owner))

    policy['weekly_off_days'] = weekly_off_days
    policy['weekly_off_source'] = weekly_off_source
    policy['assignment_sources'] = sources
    policy['approvers'] = {
        'primary_approver': _user_summary(primary_approver),
        'alternative_approver': _user_summary(alternative_approver),
        'fallback_owner': _user_summary(fallback_owner),
        'effective_approvers': effective_approvers,
        'self_approval_blocked': self_approval_blocked,
    }
    return policy


def calculate_entitlement(policy, joined_on=None, exit_on=None, year_start=None, year_end=None, as_of_date=None):
    """Compute opening/accrued entitlement and probation status for a leave year."""
    today = as_of_date or timezone.localdate()
    y_start = year_start or date(today.year, 1, 1)
    y_end = year_end or date(today.year, 12, 31)

    probation_days = policy['probation_days']
    probation_ends_on = (joined_on + timedelta(days=probation_days)) if (joined_on and probation_days > 0) else None
    in_probation = bool(probation_ends_on and today < probation_ends_on)
    probation_eligible = (not in_probation) or policy['allow_during_probation']

    active_start = y_start
    if policy['prorate_on_join'] and joined_on and joined_on > y_start:
        active_start = joined_on
    active_end = y_end
    if policy['prorate_on_exit'] and exit_on and exit_on < y_end:
        active_end = exit_on

    annual_quota = Decimal(policy['annual_quota'])
    entitled = Decimal('0.00')
    monthly_rate = (
        Decimal(policy['monthly_accrual_rate'])
        if policy['monthly_accrual_rate'] is not None
        else (annual_quota / Decimal('12'))
    )

    if active_end >= active_start:
        if policy['allocation_mode'] == 'opening':
            total_year_days = (y_end - y_start).days + 1
            active_days = (active_end - active_start).days + 1
            if active_days == total_year_days:
                entitled = annual_quota
            else:
                entitled = _q2(annual_quota * Decimal(active_days) / Decimal(total_year_days))
        else:
            cutoff = min(today, active_end)
            if cutoff >= active_start:
                accrued = Decimal('0.00')
                cursor = date(active_start.year, active_start.month, 1)
                end_month = date(cutoff.year, cutoff.month, 1)
                while cursor <= end_month:
                    days_in_month = calendar.monthrange(cursor.year, cursor.month)[1]
                    m_start = date(cursor.year, cursor.month, 1)
                    m_end = date(cursor.year, cursor.month, days_in_month)
                    span_start = max(m_start, active_start)
                    span_end = min(m_end, cutoff)
                    if span_end >= span_start:
                        active_in_month = (span_end - span_start).days + 1
                        accrued += monthly_rate * Decimal(active_in_month) / Decimal(days_in_month)
                    cursor = date(cursor.year + (cursor.month // 12), (cursor.month % 12) + 1, 1)
                entitled = _q2(accrued)
                if policy['monthly_accrual_rate'] is None and annual_quota > 0 and entitled > annual_quota:
                    entitled = annual_quota

    return {
        'year_start': y_start.isoformat(),
        'year_end': y_end.isoformat(),
        'as_of_date': today.isoformat(),
        'allocation_mode': policy['allocation_mode'],
        'annual_quota': str(_q2(annual_quota)),
        'monthly_accrual_rate': str(_q2(monthly_rate)),
        'entitled_days': str(_q2(entitled)),
        'prorated': active_start > y_start or active_end < y_end,
        'in_probation': in_probation,
        'probation_ends_on': probation_ends_on.isoformat() if probation_ends_on else None,
        'probation_eligible': probation_eligible,
        'carry_forward_limit': str(_q2(policy['carry_forward_limit'])),
        'carry_forward_expiry_months': policy['carry_forward_expiry_months'],
        'allow_negative_balance': policy['allow_negative_balance'],
        'max_negative_balance': str(_q2(policy['max_negative_balance'])),
    }


def calculate_leave_days(
    organization,
    leave_type,
    start_date,
    end_date,
    duration_type='full',
    employee=None,
    branch=None,
    as_of_date=None,
    exit_on=None,
):
    """Calculate day-by-day leave breakdown and chargeable days using Phase A schedules & holidays."""
    today = as_of_date or timezone.localdate()
    if start_date > end_date:
        raise ValueError('Start date must be on or before end date.')
    calendar_days = (end_date - start_date).days + 1
    if calendar_days > 366:
        raise ValueError('Leave calculation range cannot exceed 366 days.')
    if duration_type not in ('full', 'half_am', 'half_pm'):
        raise ValueError('Duration type must be full, half_am, or half_pm.')
    if duration_type != 'full' and start_date != end_date:
        raise ValueError('Half-day leave must start and end on the same date.')

    target_branch = branch or (employee.user.branch if employee else None)
    policy = resolve_effective_policy(
        organization, leave_type, employee=employee, branch=target_branch, as_of_date=start_date
    )

    holiday_q = Q(branch__isnull=True) | Q(branch=target_branch) if target_branch else Q(branch__isnull=True)
    holidays = list(
        Holiday.objects.filter(
            organization=organization,
            is_active=True,
            date__gte=start_date,
            date__lte=end_date,
        )
        .filter(holiday_q)
        .select_related('branch')
    )
    branch_holidays = {h.date: h for h in holidays if h.branch_id is not None}
    org_holidays = {h.date: h for h in holidays if h.branch_id is None}

    breakdown = []
    working_days = 0
    holiday_days = 0
    weekly_off_days_count = 0

    for offset in range(calendar_days):
        day = start_date + timedelta(days=offset)
        w_code = weekday_code_for_date(day)
        is_weekly_off = w_code in policy['weekly_off_days']
        holiday = branch_holidays.get(day) or org_holidays.get(day)
        is_holiday = holiday is not None

        if not is_holiday and not is_weekly_off:
            working_days += 1
            weight = Decimal('0.50') if duration_type != 'full' else Decimal('1.00')
            day_type = 'working'
            counted = True
            note = (
                'Half day (Morning)' if duration_type == 'half_am'
                else 'Half day (Afternoon)' if duration_type == 'half_pm'
                else 'Working day'
            )
        else:
            if is_holiday:
                holiday_days += 1
            if is_weekly_off:
                weekly_off_days_count += 1
            weight = Decimal('0.00')
            counted = False
            if is_holiday and is_weekly_off:
                day_type = 'holiday_and_weekly_off'
                note = f'Holiday ({holiday.name}) & Weekly off ({WEEKDAY_LABELS[w_code]})'
            elif is_holiday:
                day_type = 'holiday'
                scope_label = holiday.branch.name if holiday.branch_id else 'Organization-wide'
                note = f'Holiday: {holiday.name} ({scope_label})'
            else:
                day_type = 'weekly_off'
                note = f'Weekly off ({WEEKDAY_LABELS[w_code]})'

        breakdown.append({
            'date': day.isoformat(),
            'weekday_code': w_code,
            'weekday_label': WEEKDAY_LABELS[w_code],
            'day_type': day_type,
            'counted': counted,
            'counted_by_intervening_rule': False,
            'weight': weight,
            'holiday_name': holiday.name if holiday else None,
            'note': note,
        })

    intervening_counted = 0
    if policy['count_intervening_non_working_days'] and duration_type == 'full':
        working_indices = [idx for idx, row in enumerate(breakdown) if row['day_type'] == 'working']
        if len(working_indices) >= 2:
            first_w, last_w = working_indices[0], working_indices[-1]
            for idx in range(first_w + 1, last_w):
                if not breakdown[idx]['counted']:
                    breakdown[idx]['counted'] = True
                    breakdown[idx]['counted_by_intervening_rule'] = True
                    breakdown[idx]['weight'] = Decimal('1.00')
                    breakdown[idx]['note'] += ' · Counted (intervening non-working day rule)'
                    intervening_counted += 1

    charged_days = sum((row['weight'] for row in breakdown), Decimal('0.00'))
    for row in breakdown:
        row['weight'] = str(_q2(row['weight']))

    joined_on = employee.joined_on if employee else None
    entitlement = calculate_entitlement(
        policy, joined_on=joined_on, exit_on=exit_on, as_of_date=today
    )

    warnings = []
    if not leave_type.is_active:
        warnings.append('This leave type is currently inactive.')
    if duration_type != 'full' and not policy['allow_half_day']:
        warnings.append('Half-day leave is not allowed for this leave policy.')
    if charged_days <= 0:
        warnings.append('Selected dates contain zero chargeable leave days (only holidays or weekly offs).')
    if joined_on and policy['probation_days'] > 0:
        prob_end = joined_on + timedelta(days=policy['probation_days'])
        if start_date < prob_end and not policy['allow_during_probation']:
            warnings.append(f'Employee is in probation until {prob_end.isoformat()}; this leave type is restricted during probation.')
    if policy['advance_notice_days'] > 0:
        notice_days = (start_date - today).days
        if notice_days < policy['advance_notice_days']:
            warnings.append(
                f'Requires at least {policy["advance_notice_days"]} day(s) advance notice (selected start is {notice_days} day(s) from {today.isoformat()}).'
            )
    if policy['max_consecutive_days'] is not None and charged_days > policy['max_consecutive_days']:
        warnings.append(
            f'Requested {charged_days} day(s) exceeds maximum consecutive limit of {policy["max_consecutive_days"]} day(s).'
        )

    attachment_required = False
    if policy['requires_attachment']:
        threshold = policy['attachment_required_after_days']
        if threshold is None or charged_days > threshold:
            attachment_required = True

    serialized_policy = {
        **policy,
        'annual_quota': str(policy['annual_quota']),
        'monthly_accrual_rate': str(policy['monthly_accrual_rate']) if policy['monthly_accrual_rate'] is not None else None,
        'carry_forward_limit': str(policy['carry_forward_limit']),
        'max_negative_balance': str(policy['max_negative_balance']),
        'max_consecutive_days': str(policy['max_consecutive_days']) if policy['max_consecutive_days'] is not None else None,
        'attachment_required_after_days': str(policy['attachment_required_after_days']) if policy['attachment_required_after_days'] is not None else None,
    }

    return {
        'start_date': start_date.isoformat(),
        'end_date': end_date.isoformat(),
        'duration_type': duration_type,
        'calendar_days': calendar_days,
        'working_days': working_days,
        'holiday_days': holiday_days,
        'weekly_off_days': weekly_off_days_count,
        'intervening_counted_days': intervening_counted,
        'charged_days': str(_q2(charged_days)),
        'eligible': len(warnings) == 0,
        'warnings': warnings,
        'attachment_required': attachment_required,
        'effective_policy': serialized_policy,
        'entitlement': entitlement,
        'approvers': policy['approvers'],
        'day_breakdown': breakdown,
    }
