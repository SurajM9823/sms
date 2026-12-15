"""Concurrency-safe Leave Balance & Immutable Ledger Service (Phase C)."""
import calendar
from collections import OrderedDict
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from .leave_engine import calculate_entitlement, calculate_leave_days, resolve_effective_policy
from .models import Employee, LeaveBalance, LeaveLedgerEntry, LeaveType

TWO_PLACES = Decimal('0.01')


class LeaveLedgerError(Exception):
    def __init__(self, message, fields=None):
        super().__init__(message)
        self.message = message
        self.fields = fields or {}


class ConcurrencyConflictError(LeaveLedgerError):
    pass


class InsufficientBalanceError(LeaveLedgerError):
    pass


def _q2(value):
    return Decimal(value).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _employee_org(employee):
    if not employee or not employee.user_id or not employee.user.branch_id:
        raise LeaveLedgerError('Employee must belong to an active organization branch.')
    return employee.user.branch.organization


def get_or_create_balance(employee, leave_type, leave_year, *, as_of_date=None):
    """Initialize LeaveBalance row if missing using resolved policy defaults context."""
    org = _employee_org(employee)
    if leave_type.organization_id != org.pk:
        raise LeaveLedgerError('Leave type does not belong to the employee organization.')
    if leave_year < 2000 or leave_year > 2100:
        raise LeaveLedgerError('Leave year must be between 2000 and 2100.', {'leave_year': ['Invalid leave year.']})

    policy = resolve_effective_policy(
        org,
        leave_type,
        employee=employee,
        as_of_date=as_of_date or date(leave_year, 1, 1),
    )
    with transaction.atomic():
        balance = LeaveBalance.objects.filter(
            organization=org,
            employee=employee,
            leave_type=leave_type,
            leave_year=leave_year,
        ).first()
        if balance is None:
            try:
                balance = LeaveBalance.objects.create(
                    organization=org,
                    employee=employee,
                    leave_type=leave_type,
                    leave_year=leave_year,
                )
            except IntegrityError:
                balance = LeaveBalance.objects.get(
                    organization=org,
                    employee=employee,
                    leave_type=leave_type,
                    leave_year=leave_year,
                )
    return balance, policy


def record_ledger_transaction(
    employee,
    leave_type,
    leave_year,
    transaction_type,
    amount,
    reason,
    actor=None,
    *,
    reference_code='',
    is_historical=False,
    historical_start_date=None,
    historical_end_date=None,
    expected_version=None,
    allow_override_negative=False,
    as_of_date=None,
):
    """Atomically update LeaveBalance with optimistic version locking and append LeaveLedgerEntry."""
    valid_types = {choice[0] for choice in LeaveLedgerEntry.TRANSACTION_TYPES}
    if transaction_type not in valid_types:
        raise LeaveLedgerError('Unsupported leave ledger transaction type.')

    if not isinstance(reason, str) or not reason.strip():
        raise LeaveLedgerError('Reason is required for every leave balance transaction.', {'reason': ['Reason is required.']})
    clean_reason = reason.strip()

    try:
        delta = _q2(amount)
    except (InvalidOperation, ValueError, TypeError):
        raise LeaveLedgerError('Enter a valid numeric amount.', {'amount': ['Enter a valid number.']}) from None

    if delta == Decimal('0.00'):
        raise LeaveLedgerError('Transaction amount cannot be zero.', {'amount': ['Amount must be non-zero.']})

    if transaction_type in ('opening', 'accrual', 'carry_forward', 'cancellation_reversal') and delta <= Decimal('0.00'):
        raise LeaveLedgerError(f'{transaction_type.replace("_", " ").title()} amount must be greater than zero.')
    if transaction_type in ('approved_usage', 'expiry', 'historical_entry') and delta >= Decimal('0.00'):
        raise LeaveLedgerError(f'{transaction_type.replace("_", " ").title()} amount must be a deduction.')

    org = _employee_org(employee)
    if leave_type.organization_id != org.pk:
        raise LeaveLedgerError('Leave type does not belong to the employee organization.')

    with transaction.atomic():
        get_or_create_balance(employee, leave_type, leave_year, as_of_date=as_of_date)
        balance = (
            LeaveBalance.objects.select_for_update()
            .filter(
                organization=org,
                employee=employee,
                leave_type=leave_type,
                leave_year=leave_year,
            )
            .get()
        )

        if expected_version is not None and balance.version != expected_version:
            raise ConcurrencyConflictError(
                'This leave balance changed since you loaded it. Refresh and retry.'
            )

        policy = resolve_effective_policy(
            org,
            leave_type,
            employee=employee,
            as_of_date=as_of_date or date(leave_year, 1, 1),
        )

        new_opening = balance.opening_balance
        new_accrued = balance.accrued
        new_used = balance.used
        new_pending = balance.pending
        new_adjusted = balance.adjusted
        new_carried = balance.carried_forward
        new_expired = balance.expired

        if transaction_type == 'opening':
            new_opening = _q2(new_opening + delta)
        elif transaction_type == 'accrual':
            new_accrued = _q2(new_accrued + delta)
        elif transaction_type == 'carry_forward':
            new_carried = _q2(new_carried + delta)
        elif transaction_type == 'adjustment':
            new_adjusted = _q2(new_adjusted + delta)
        elif transaction_type in ('approved_usage', 'historical_entry'):
            new_used = _q2(new_used + abs(delta))
        elif transaction_type == 'cancellation_reversal':
            if new_used < delta:
                raise LeaveLedgerError('Cancellation reversal exceeds recorded used leave.')
            new_used = _q2(new_used - delta)
        elif transaction_type == 'expiry':
            new_expired = _q2(new_expired + abs(delta))

        new_available = _q2(
            new_opening + new_accrued + new_carried + new_adjusted - new_used - new_pending - new_expired
        )

        if delta < Decimal('0.00'):
            min_allowed = (
                -Decimal(policy['max_negative_balance'])
                if policy['allow_negative_balance']
                else Decimal('0.00')
            )
            if new_available < min_allowed and not allow_override_negative:
                raise InsufficientBalanceError(
                    f'Insufficient {leave_type.name} balance. Available: {balance.available_balance}, '
                    f'requested change: {delta}, policy minimum allowed: {min_allowed}.',
                    {'amount': ['Insufficient leave balance under active policy limits.']},
                )

        updated = LeaveBalance.objects.filter(pk=balance.pk, version=balance.version).update(
            opening_balance=new_opening,
            accrued=new_accrued,
            used=new_used,
            pending=new_pending,
            adjusted=new_adjusted,
            carried_forward=new_carried,
            expired=new_expired,
            version=F('version') + 1,
            updated_at=timezone.now(),
        )
        if updated != 1:
            raise ConcurrencyConflictError(
                'This leave balance was updated by another request. Refresh and retry.'
            )

        entry = LeaveLedgerEntry(
            organization=org,
            employee=employee,
            leave_type=leave_type,
            leave_year=leave_year,
            transaction_type=transaction_type,
            amount=delta,
            balance_after=new_available,
            reference_code=(reference_code or '').strip(),
            is_historical=is_historical,
            historical_start_date=historical_start_date,
            historical_end_date=historical_end_date,
            reason=clean_reason,
            created_by=actor,
        )
        entry.full_clean()
        entry.save()
        balance.refresh_from_db()
        return balance, entry


def initialize_or_accrue_balances(
    organization,
    actor,
    *,
    mode,
    leave_year,
    month=None,
    employees=None,
    leave_types=None,
    branch=None,
):
    """Run annual opening allocation or idempotent per-period monthly accrual for active employees."""
    if mode not in ('opening', 'monthly_accrual'):
        raise LeaveLedgerError('Mode must be opening or monthly_accrual.', {'mode': ['Invalid mode.']})
    if leave_year < 2000 or leave_year > 2100:
        raise LeaveLedgerError('Leave year must be between 2000 and 2100.', {'leave_year': ['Invalid leave year.']})

    if mode == 'monthly_accrual':
        if month is None or month < 1 or month > 12:
            raise LeaveLedgerError('Select a valid month (1-12) for monthly accrual.', {'month': ['Invalid month.']})
        period_date = date(leave_year, month, calendar.monthrange(leave_year, month)[1])
        ref_code = f'ACCRUAL-{leave_year}-{month:02d}'
        tx_type = 'accrual'
    else:
        month = None
        period_date = date(leave_year, 1, 1)
        ref_code = f'OPENING-{leave_year}'
        tx_type = 'opening'

    emp_qs = (
        employees
        if employees is not None
        else Employee.objects.filter(
            user__branch__organization=organization,
            user__is_active=True,
            user__branch__status='Active',
        ).select_related('user__branch', 'designation')
    )
    if branch is not None:
        emp_qs = emp_qs.filter(user__branch=branch)

    lt_qs = (
        leave_types
        if leave_types is not None
        else LeaveType.objects.filter(organization=organization, is_active=True)
    )

    emp_list = list(emp_qs.order_by('user__first_name', 'pk'))
    lt_list = list(lt_qs.order_by('name', 'pk'))

    credited_count = 0
    skipped_count = 0
    details = []

    for emp in emp_list:
        for lt in lt_list:
            policy = resolve_effective_policy(organization, lt, employee=emp, as_of_date=period_date)
            if policy['allocation_mode'] != mode:
                continue

            with transaction.atomic():
                balance, _ = get_or_create_balance(emp, lt, leave_year, as_of_date=period_date)
                already_posted = LeaveLedgerEntry.objects.filter(
                    organization=organization,
                    employee=emp,
                    leave_type=lt,
                    leave_year=leave_year,
                    transaction_type=tx_type,
                    reference_code=ref_code,
                ).exists()
                if already_posted:
                    skipped_count += 1
                    details.append({
                        'employee_id': emp.pk,
                        'employee': str(emp),
                        'leave_type_id': lt.pk,
                        'leave_type': lt.code,
                        'status': 'skipped_already_processed',
                        'amount': '0.00',
                    })
                    continue

                if mode == 'opening':
                    entitlement = calculate_entitlement(
                        policy,
                        joined_on=emp.joined_on,
                        year_start=date(leave_year, 1, 1),
                        year_end=date(leave_year, 12, 31),
                        as_of_date=date(leave_year, 12, 31),
                    )
                    credit = _q2(entitlement['entitled_days'])
                    reason = (
                        f'Annual opening allocation for {leave_year}'
                        + (' (prorated on join date)' if entitlement['prorated'] else '')
                    )
                else:
                    days_in_month = calendar.monthrange(leave_year, month)[1]
                    m_start = date(leave_year, month, 1)
                    m_end = date(leave_year, month, days_in_month)
                    if emp.joined_on and emp.joined_on > m_end:
                        skipped_count += 1
                        details.append({
                            'employee_id': emp.pk,
                            'employee': str(emp),
                            'leave_type_id': lt.pk,
                            'leave_type': lt.code,
                            'status': 'skipped_not_joined',
                            'amount': '0.00',
                        })
                        continue
                    span_start = max(m_start, emp.joined_on) if (policy['prorate_on_join'] and emp.joined_on) else m_start
                    active_in_month = (m_end - span_start).days + 1
                    annual_quota = Decimal(policy['annual_quota'])
                    monthly_rate = (
                        Decimal(policy['monthly_accrual_rate'])
                        if policy['monthly_accrual_rate'] is not None
                        else (annual_quota / Decimal('12'))
                    )
                    if active_in_month < days_in_month:
                        credit = _q2(monthly_rate * Decimal(active_in_month) / Decimal(days_in_month))
                    else:
                        credit = _q2(monthly_rate)
                    if policy['monthly_accrual_rate'] is None and annual_quota > Decimal('0.00'):
                        remaining_cap = max(Decimal('0.00'), _q2(annual_quota - balance.accrued))
                        credit = min(credit, remaining_cap)
                    reason = (
                        f'Monthly leave accrual for {leave_year}-{month:02d}'
                        + (' (prorated)' if active_in_month < days_in_month else '')
                    )

                if credit <= Decimal('0.00'):
                    skipped_count += 1
                    details.append({
                        'employee_id': emp.pk,
                        'employee': str(emp),
                        'leave_type_id': lt.pk,
                        'leave_type': lt.code,
                        'status': 'skipped_zero_credit',
                        'amount': '0.00',
                    })
                    continue

                record_ledger_transaction(
                    emp,
                    lt,
                    leave_year,
                    tx_type,
                    credit,
                    reason,
                    actor=actor,
                    reference_code=ref_code,
                    as_of_date=period_date,
                )
                credited_count += 1
                details.append({
                    'employee_id': emp.pk,
                    'employee': str(emp),
                    'leave_type_id': lt.pk,
                    'leave_type': lt.code,
                    'status': 'credited',
                    'amount': str(credit),
                })

    return {
        'mode': mode,
        'leave_year': leave_year,
        'month': month,
        'reference_code': ref_code,
        'credited_count': credited_count,
        'skipped_count': skipped_count,
        'details': details,
    }


def _normalize_duration(duration_type, half_day_session=''):
    raw = (duration_type or 'full').strip().lower()
    if raw in ('full', 'half_am', 'half_pm'):
        return raw
    if raw == 'half':
        sess = (half_day_session or '').strip().lower()
        if sess in ('am', 'morning', 'first_half', 'half_am'):
            return 'half_am'
        if sess in ('pm', 'afternoon', 'second_half', 'half_pm'):
            return 'half_pm'
        raise LeaveLedgerError(
            'Choose Morning or Afternoon session for half-day leave.',
            {'half_day_session': ['Select morning or afternoon session.']},
        )
    raise LeaveLedgerError('Duration type must be full, half_am, or half_pm.')


def record_historical_leave(
    employee,
    leave_type,
    start_date,
    end_date,
    duration_type='full',
    half_day_session='',
    reason='',
    actor=None,
    *,
    expected_version=None,
    allow_override_negative=False,
):
    """Calculate working days via Phase B engine, deduct used balance, and log historical ledger entry."""
    if not isinstance(reason, str) or not reason.strip():
        raise LeaveLedgerError('Reason is required when recording historical leave.', {'reason': ['Reason is required.']})

    org = _employee_org(employee)
    if leave_type.organization_id != org.pk:
        raise LeaveLedgerError('Leave type does not belong to the employee organization.')

    normalized_duration = _normalize_duration(duration_type, half_day_session)

    try:
        preview = calculate_leave_days(
            org,
            leave_type,
            start_date=start_date,
            end_date=end_date,
            duration_type=normalized_duration,
            employee=employee,
            as_of_date=start_date,
        )
    except ValueError as err:
        raise LeaveLedgerError(str(err)) from None

    if normalized_duration != 'full' and not preview['effective_policy']['allow_half_day']:
        raise LeaveLedgerError('Half-day leave is not allowed for this leave policy.')

    total_charged = _q2(preview['charged_days'])
    if total_charged <= Decimal('0.00'):
        raise LeaveLedgerError(
            'Selected dates contain zero chargeable leave days (only holidays or weekly offs).'
        )

    overlap = LeaveLedgerEntry.objects.filter(
        organization=org,
        employee=employee,
        is_historical=True,
        historical_start_date__lte=end_date,
        historical_end_date__gte=start_date,
    ).exists()
    if overlap:
        raise LeaveLedgerError(
            'An existing historical leave entry already overlaps these dates for this employee.'
        )

    per_year = OrderedDict()
    for row in preview['day_breakdown']:
        w = _q2(row['weight'])
        if w <= Decimal('0.00'):
            continue
        day_obj = date.fromisoformat(row['date'])
        bucket = per_year.setdefault(day_obj.year, {'amount': Decimal('0.00'), 'start': day_obj, 'end': day_obj})
        bucket['amount'] = _q2(bucket['amount'] + w)
        if day_obj < bucket['start']:
            bucket['start'] = day_obj
        if day_obj > bucket['end']:
            bucket['end'] = day_obj

    ref_code = f'HIST-{start_date.isoformat()}:{end_date.isoformat()}'
    results = []
    with transaction.atomic():
        for idx, (yr, info) in enumerate(per_year.items()):
            bal, entry = record_ledger_transaction(
                employee,
                leave_type,
                yr,
                'historical_entry',
                -info['amount'],
                reason,
                actor=actor,
                reference_code=ref_code,
                is_historical=True,
                historical_start_date=info['start'] if len(per_year) > 1 else start_date,
                historical_end_date=info['end'] if len(per_year) > 1 else end_date,
                expected_version=expected_version if idx == 0 else None,
                allow_override_negative=allow_override_negative,
                as_of_date=info['start'],
            )
            results.append((bal, entry))

    return {
        'balances': [item[0] for item in results],
        'entries': [item[1] for item in results],
        'charged_days': str(total_charged),
        'preview': preview,
    }


def hold_pending_leave(employee, leave_type, year_amounts, *, policy=None, as_of_date=None):
    """Hold requested chargeable days in LeaveBalance.pending (without deducting used balance)."""
    org = _employee_org(employee)
    with transaction.atomic():
        for yr, raw_days in sorted(year_amounts.items()):
            days = _q2(raw_days)
            if days <= Decimal('0.00'):
                continue
            get_or_create_balance(employee, leave_type, yr, as_of_date=as_of_date or date(yr, 1, 1))
            balance = (
                LeaveBalance.objects.select_for_update()
                .filter(organization=org, employee=employee, leave_type=leave_type, leave_year=yr)
                .get()
            )
            eff_policy = policy or resolve_effective_policy(
                org, leave_type, employee=employee, as_of_date=as_of_date or date(yr, 1, 1)
            )
            new_available = _q2(balance.available_balance - days)
            min_allowed = (
                -Decimal(eff_policy['max_negative_balance'])
                if eff_policy['allow_negative_balance']
                else Decimal('0.00')
            )
            if new_available < min_allowed:
                raise InsufficientBalanceError(
                    f'Insufficient {leave_type.name} balance for {yr}. Available after pending holds: '
                    f'{balance.available_balance}, requested: {days}, minimum allowed: {min_allowed}.',
                    {'leave_type': ['Insufficient leave balance.']},
                )
            updated = LeaveBalance.objects.filter(pk=balance.pk, version=balance.version).update(
                pending=_q2(balance.pending + days),
                version=F('version') + 1,
                updated_at=timezone.now(),
            )
            if updated != 1:
                raise ConcurrencyConflictError('Leave balance changed while placing pending hold. Refresh and retry.')


def release_pending_leave(employee, leave_type, year_amounts, *, as_of_date=None):
    """Release held pending leave days on rejection, return for correction, or withdrawal."""
    org = _employee_org(employee)
    with transaction.atomic():
        for yr, raw_days in sorted(year_amounts.items()):
            days = _q2(raw_days)
            if days <= Decimal('0.00'):
                continue
            balance = (
                LeaveBalance.objects.select_for_update()
                .filter(organization=org, employee=employee, leave_type=leave_type, leave_year=yr)
                .first()
            )
            if balance is None:
                continue
            new_pending = max(Decimal('0.00'), _q2(balance.pending - days))
            updated = LeaveBalance.objects.filter(pk=balance.pk, version=balance.version).update(
                pending=new_pending,
                version=F('version') + 1,
                updated_at=timezone.now(),
            )
            if updated != 1:
                raise ConcurrencyConflictError('Leave balance changed while releasing pending hold. Refresh and retry.')


def commit_pending_to_used(employee, leave_type, year_amounts, *, reference_code='', reason='', actor=None):
    """Convert pending leave hold into approved_usage and write immutable LeaveLedgerEntry."""
    org = _employee_org(employee)
    clean_reason = (reason or 'Leave request approved').strip()
    entries = []
    with transaction.atomic():
        for yr, raw_days in sorted(year_amounts.items()):
            days = _q2(raw_days)
            if days <= Decimal('0.00'):
                continue
            get_or_create_balance(employee, leave_type, yr, as_of_date=date(yr, 1, 1))
            balance = (
                LeaveBalance.objects.select_for_update()
                .filter(organization=org, employee=employee, leave_type=leave_type, leave_year=yr)
                .get()
            )
            new_pending = max(Decimal('0.00'), _q2(balance.pending - days))
            new_used = _q2(balance.used + days)
            new_available = _q2(
                balance.opening_balance
                + balance.accrued
                + balance.carried_forward
                + balance.adjusted
                - new_used
                - new_pending
                - balance.expired
            )
            updated = LeaveBalance.objects.filter(pk=balance.pk, version=balance.version).update(
                pending=new_pending,
                used=new_used,
                version=F('version') + 1,
                updated_at=timezone.now(),
            )
            if updated != 1:
                raise ConcurrencyConflictError('Leave balance changed while committing approval. Refresh and retry.')
            entry = LeaveLedgerEntry(
                organization=org,
                employee=employee,
                leave_type=leave_type,
                leave_year=yr,
                transaction_type='approved_usage',
                amount=-days,
                balance_after=new_available,
                reference_code=(reference_code or '').strip(),
                is_historical=False,
                reason=clean_reason,
                created_by=actor,
            )
            entry.full_clean()
            entry.save()
            entries.append(entry)
    return entries


def reverse_approved_leave(employee, leave_type, year_amounts, *, reference_code='', reason='', actor=None):
    """
    Reverse approved leave usage via cancellation_reversal LeaveLedgerEntry.

    Note: Finalized payroll periods are never silently altered by leave reversals; any payroll
    reconciliation for prior finalized pay cycles must be handled as an explicit next-cycle adjustment.
    """
    entries = []
    with transaction.atomic():
        for yr, raw_days in sorted(year_amounts.items()):
            days = _q2(raw_days)
            if days <= Decimal('0.00'):
                continue
            _, entry = record_ledger_transaction(
                employee,
                leave_type,
                yr,
                'cancellation_reversal',
                days,
                reason,
                actor=actor,
                reference_code=reference_code,
                allow_override_negative=True,
                as_of_date=date(yr, 1, 1),
            )
            entries.append(entry)
    return entries
