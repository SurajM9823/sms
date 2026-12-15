"""Leave Request Workflow, Validation, Policy Snapshotting & Attachment Helpers (Phase D)."""
import hashlib
import uuid
from collections import OrderedDict
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone
from .leave_engine import calculate_leave_days
from .leave_ledger import (
    ConcurrencyConflictError,
    InsufficientBalanceError,
    LeaveLedgerError,
    _q2,
    commit_pending_to_used,
    hold_pending_leave,
    record_ledger_transaction,
    release_pending_leave,
    reverse_approved_leave,
)
from .models import LeaveAttachment, LeaveEvent, LeaveRequest, User

ALLOWED_ATTACHMENT_SIGNATURES = {
    '.pdf': lambda hdr: hdr.startswith(b'%PDF-'),
    '.png': lambda hdr: hdr.startswith(b'\x89PNG\r\n\x1a\n'),
    '.jpg': lambda hdr: hdr.startswith(b'\xff\xd8\xff'),
    '.jpeg': lambda hdr: hdr.startswith(b'\xff\xd8\xff'),
    '.webp': lambda hdr: hdr.startswith(b'RIFF') and hdr[8:12] == b'WEBP',
}
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024


class LeaveRequestError(Exception):
    def __init__(self, message, fields=None):
        super().__init__(message)
        self.message = message
        self.fields = fields or {}


def normalize_leave_duration(duration_type='full_day', half_day_session=''):
    raw = (duration_type or 'full_day').strip().lower()
    if raw in ('full', 'full_day'):
        return 'full_day', '', 'full'
    if raw in ('half_am',):
        return 'half_day', 'morning', 'half_am'
    if raw in ('half_pm',):
        return 'half_day', 'afternoon', 'half_pm'
    if raw in ('half', 'half_day'):
        sess = (half_day_session or '').strip().lower()
        if sess in ('am', 'morning', 'first_half', 'half_am'):
            return 'half_day', 'morning', 'half_am'
        if sess in ('pm', 'afternoon', 'second_half', 'half_pm'):
            return 'half_day', 'afternoon', 'half_pm'
        raise LeaveRequestError(
            'Select Morning or Afternoon session for half-day leave.',
            {'half_day_session': ['Select Morning or Afternoon session.']},
        )
    raise LeaveRequestError(
        'Duration type must be full_day or half_day.',
        {'duration_type': ['Invalid duration type.']},
    )


def year_amounts_from_snapshot(preview_or_snapshot, fallback_year=None, fallback_days=None):
    breakdown = (preview_or_snapshot or {}).get('day_breakdown') or []
    totals = OrderedDict()
    for day_row in breakdown:
        w = _q2(day_row.get('weight', '0.00'))
        if w <= Decimal('0.00'):
            continue
        yr = int(str(day_row['date'])[:4])
        totals[yr] = _q2(totals.get(yr, Decimal('0.00')) + w)
    if not totals and fallback_year is not None and fallback_days is not None:
        totals[int(fallback_year)] = _q2(fallback_days)
    return totals


def year_amounts_from_request(leave_request):
    return year_amounts_from_snapshot(
        leave_request.policy_snapshot,
        fallback_year=leave_request.start_date.year,
        fallback_days=leave_request.calculated_days,
    )


def validate_uploaded_files(files):
    validated = []
    for upload in files or []:
        if not upload or not (0 < upload.size <= MAX_ATTACHMENT_BYTES):
            raise LeaveRequestError('Supporting documents must be PNG, JPEG, WebP images or PDF files up to 5 MB.')
        suffix = Path(upload.name).suffix.lower()
        hdr = upload.read(16)
        upload.seek(0)
        checker = ALLOWED_ATTACHMENT_SIGNATURES.get(suffix)
        if not checker or not checker(hdr):
            raise LeaveRequestError('Only valid PDF, PNG, JPEG, or WebP files are allowed as supporting documents.')
        digest = hashlib.sha256()
        for chunk in upload.chunks():
            digest.update(chunk)
        upload.seek(0)
        validated.append((upload, digest.hexdigest()))
    return validated


def attach_validated_files(leave_request, validated_files, uploaded_by):
    saved = []
    for upload, sha_hex in validated_files:
        rec = LeaveAttachment(
            organization=leave_request.organization,
            leave_request=leave_request,
            file=upload,
            original_name=Path(upload.name).name[:255],
            content_type=getattr(upload, 'content_type', '')[:120] or '',
            file_size=upload.size,
            sha256=sha_hex,
            uploaded_by=uploaded_by,
        )
        try:
            rec.save()
        except Exception:
            if rec.file.name and rec.file._committed:
                rec.file.delete(save=False)
            raise
        saved.append(rec)
    return saved


def check_leave_overlap(organization, employee, start_date, end_date, duration_type, half_day_session, exclude_pk=None):
    qs = LeaveRequest.objects.filter(
        organization=organization,
        employee=employee,
        status__in=['pending', 'approved', 'cancellation_requested'],
        start_date__lte=end_date,
        end_date__gte=start_date,
    )
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)

    for existing in qs:
        if (
            duration_type == 'half_day'
            and existing.duration_type == 'half_day'
            and start_date == end_date
            and existing.start_date == existing.end_date == start_date
            and existing.half_day_session != half_day_session
        ):
            continue
        raise LeaveRequestError(
            f'These dates overlap with an existing {existing.get_status_display().lower()} leave request '
            f'({existing.start_date.isoformat()} to {existing.end_date.isoformat()}).',
            {'start_date': ['Overlaps with an existing leave request.']},
        )


def _validate_request_policy_and_preview(
    organization,
    employee,
    leave_type,
    start_date,
    end_date,
    duration_type,
    half_day_session,
    *,
    has_attachments=False,
    exclude_pk=None,
):
    if not leave_type.is_active:
        raise LeaveRequestError('This leave type is inactive and cannot accept new requests.', {'leave_type': ['Inactive leave type.']})

    dur_model, sess_model, dur_engine = normalize_leave_duration(duration_type, half_day_session)

    today = timezone.localdate()
    try:
        preview = calculate_leave_days(
            organization,
            leave_type,
            start_date=start_date,
            end_date=end_date,
            duration_type=dur_engine,
            employee=employee,
            branch=employee.user.branch,
            as_of_date=today,
        )
    except ValueError as err:
        raise LeaveRequestError(str(err)) from None

    eff = preview['effective_policy']
    charged = _q2(preview['charged_days'])

    if dur_model == 'half_day' and not eff['allow_half_day']:
        raise LeaveRequestError('Half-day leave is not permitted by this leave policy.', {'duration_type': ['Half-day not allowed.']})
    if charged <= Decimal('0.00'):
        raise LeaveRequestError(
            'Selected dates contain zero chargeable leave days (holidays or weekly offs only).',
            {'start_date': ['No working days selected.']},
        )
    if employee.joined_on and eff['probation_days'] > 0 and not eff['allow_during_probation']:
        from datetime import timedelta
        prob_end = employee.joined_on + timedelta(days=eff['probation_days'])
        if start_date < prob_end:
            raise LeaveRequestError(
                f'This leave type is restricted during probation until {prob_end.isoformat()}.',
                {'leave_type': ['Restricted during probation.']},
            )
    if eff['advance_notice_days'] > 0:
        notice = (start_date - today).days
        if notice < eff['advance_notice_days']:
            raise LeaveRequestError(
                f'Requires at least {eff["advance_notice_days"]} day(s) advance notice.',
                {'start_date': ['Insufficient advance notice.']},
            )
    if eff['max_consecutive_days'] is not None and charged > _q2(eff['max_consecutive_days']):
        raise LeaveRequestError(
            f'Requested {charged} day(s) exceeds the maximum consecutive limit of {eff["max_consecutive_days"]} day(s).',
            {'end_date': ['Exceeds maximum consecutive days.']},
        )
    if preview['attachment_required'] and not has_attachments:
        raise LeaveRequestError(
            'A supporting document attachment is required for this leave request.',
            {'attachments': ['Supporting document is required.']},
        )

    check_leave_overlap(
        organization,
        employee,
        start_date,
        end_date,
        dur_model,
        sess_model,
        exclude_pk=exclude_pk,
    )
    return dur_model, sess_model, preview


def _resolve_initial_approvers(employee, preview):
    approvers_info = preview.get('approvers') or {}
    primary = approvers_info.get('primary_approver')
    alternative = approvers_info.get('alternative_approver')
    fallback = approvers_info.get('fallback_owner')

    assigned_id = None
    delegated_id = None
    for candidate in (primary, fallback):
        if candidate and candidate['id'] != employee.user_id:
            assigned_id = candidate['id']
            break
    if alternative and alternative['id'] != employee.user_id and alternative['id'] != assigned_id:
        delegated_id = alternative['id']
    return assigned_id, delegated_id


def submit_leave_request(
    organization,
    employee,
    leave_type,
    start_date,
    end_date,
    duration_type,
    half_day_session,
    reason,
    actor,
    *,
    request_id=None,
    uploaded_files=None,
):
    if not isinstance(reason, str) or not reason.strip():
        raise LeaveRequestError('Reason is required for a leave request.', {'reason': ['Reason is required.']})
    clean_reason = reason.strip()

    if request_id:
        try:
            parsed_uuid = uuid.UUID(str(request_id))
        except (ValueError, TypeError):
            raise LeaveRequestError('Invalid request_id format.', {'request_id': ['Invalid UUID.']}) from None
        existing = LeaveRequest.objects.filter(organization=organization, request_id=parsed_uuid).first()
        if existing:
            if existing.employee_id != employee.pk:
                raise PermissionDenied
            return existing, False
    else:
        parsed_uuid = uuid.uuid4()

    validated_files = validate_uploaded_files(uploaded_files)
    dur_model, sess_model, preview = _validate_request_policy_and_preview(
        organization,
        employee,
        leave_type,
        start_date,
        end_date,
        duration_type,
        half_day_session,
        has_attachments=bool(validated_files),
    )

    year_amounts = year_amounts_from_snapshot(preview, start_date.year, preview['charged_days'])
    assigned_id, delegated_id = _resolve_initial_approvers(employee, preview)

    try:
        with transaction.atomic():
            hold_pending_leave(
                employee,
                leave_type,
                year_amounts,
                policy=preview['effective_policy'],
                as_of_date=start_date,
            )
            row = LeaveRequest(
                organization=organization,
                employee=employee,
                branch=employee.user.branch,
                leave_type=leave_type,
                start_date=start_date,
                end_date=end_date,
                duration_type=dur_model,
                half_day_session=sess_model,
                calculated_days=_q2(preview['charged_days']),
                working_days_count=_q2(preview['working_days']),
                excluded_holidays_count=int(preview['holiday_days']),
                excluded_weekly_offs_count=int(preview['weekly_off_days']),
                reason=clean_reason,
                status='pending',
                policy_snapshot=preview,
                assigned_approver_id=assigned_id,
                delegated_approver_id=delegated_id,
                request_id=parsed_uuid,
            )
            row.full_clean()
            row.save()
            attach_validated_files(row, validated_files, actor)
            LeaveEvent.objects.create(
                organization=organization,
                leave_request=row,
                actor=actor,
                action='submitted',
                from_status='',
                to_status='pending',
                reason=clean_reason,
                metadata={'calculated_days': str(row.calculated_days)},
            )
    except IntegrityError:
        existing = LeaveRequest.objects.filter(organization=organization, request_id=parsed_uuid).first()
        if existing and existing.employee_id == employee.pk:
            return existing, False
        raise
    except (InsufficientBalanceError, ConcurrencyConflictError, LeaveLedgerError) as err:
        raise LeaveRequestError(err.message, err.fields) from None

    return row, True


def resubmit_leave_request(
    leave_request,
    leave_type,
    start_date,
    end_date,
    duration_type,
    half_day_session,
    reason,
    actor,
    *,
    expected_version=None,
    uploaded_files=None,
):
    if leave_request.employee.user_id != actor.pk:
        raise PermissionDenied
    if leave_request.status not in ('returned', 'pending'):
        raise LeaveRequestError('Only returned or pending leave requests can be edited and resubmitted.')
    if not isinstance(reason, str) or not reason.strip():
        raise LeaveRequestError('Reason is required when updating a leave request.', {'reason': ['Reason is required.']})
    clean_reason = reason.strip()

    validated_files = validate_uploaded_files(uploaded_files)
    has_any_attachment = bool(validated_files) or leave_request.attachments.exists()

    dur_model, sess_model, preview = _validate_request_policy_and_preview(
        leave_request.organization,
        leave_request.employee,
        leave_type,
        start_date,
        end_date,
        duration_type,
        half_day_session,
        has_attachments=has_any_attachment,
        exclude_pk=leave_request.pk,
    )

    new_year_amounts = year_amounts_from_snapshot(preview, start_date.year, preview['charged_days'])
    assigned_id, delegated_id = _resolve_initial_approvers(leave_request.employee, preview)
    old_status = leave_request.status

    try:
        with transaction.atomic():
            locked = LeaveRequest.objects.select_for_update().get(pk=leave_request.pk)
            if expected_version is not None and locked.version != expected_version:
                raise ConcurrencyConflictError('This leave request changed since you opened it. Refresh and retry.')
            if locked.status not in ('returned', 'pending'):
                raise LeaveRequestError('Only returned or pending leave requests can be edited and resubmitted.')

            if locked.status == 'pending':
                release_pending_leave(
                    locked.employee,
                    locked.leave_type,
                    year_amounts_from_request(locked),
                )

            hold_pending_leave(
                locked.employee,
                leave_type,
                new_year_amounts,
                policy=preview['effective_policy'],
                as_of_date=start_date,
            )

            LeaveRequest.objects.filter(pk=locked.pk, version=locked.version).update(
                leave_type=leave_type,
                start_date=start_date,
                end_date=end_date,
                duration_type=dur_model,
                half_day_session=sess_model,
                calculated_days=_q2(preview['charged_days']),
                working_days_count=_q2(preview['working_days']),
                excluded_holidays_count=int(preview['holiday_days']),
                excluded_weekly_offs_count=int(preview['weekly_off_days']),
                reason=clean_reason,
                status='pending',
                policy_snapshot=preview,
                assigned_approver_id=assigned_id,
                delegated_approver_id=delegated_id,
                decision_reason='',
                version=F('version') + 1,
                updated_at=timezone.now(),
            )
            locked.refresh_from_db()
            attach_validated_files(locked, validated_files, actor)
            LeaveEvent.objects.create(
                organization=locked.organization,
                leave_request=locked,
                actor=actor,
                action='resubmitted',
                from_status=old_status,
                to_status='pending',
                reason=clean_reason,
                metadata={'calculated_days': str(locked.calculated_days)},
            )
    except ConcurrencyConflictError:
        raise
    except (InsufficientBalanceError, LeaveLedgerError) as err:
        raise LeaveRequestError(err.message, err.fields) from None

    return locked


def can_review_leave_request(scope, leave_request):
    if scope.organization.pk != leave_request.organization_id:
        return False
    # Self-approval is strictly blocked regardless of role or delegation.
    if scope.user.pk == leave_request.employee.user_id:
        return False
    if scope.owner:
        return True
    if scope.user.pk in (leave_request.assigned_approver_id, leave_request.delegated_approver_id):
        return True
    if scope.manage_employees and scope.branches.filter(pk=leave_request.branch_id).exists():
        return True
    return False


def perform_leave_action(
    scope,
    leave_request,
    action,
    *,
    reason='',
    expected_version=None,
    delegated_approver=None,
    adjustment_amount=None,
):
    actor = scope.user
    clean_reason = reason.strip() if isinstance(reason, str) else ''

    reviewer_actions = {
        'approve',
        'reject',
        'return',
        'approve_cancel',
        'reject_cancel',
        'delegate',
        'mark_payroll_finalized',
        'payroll_correction',
    }
    payroll_actions = {'mark_payroll_finalized', 'payroll_correction'}
    employee_actions = {'withdraw', 'request_cancel'}
    if action not in reviewer_actions | employee_actions:
        raise LeaveRequestError('Unsupported leave request action.')

    if action in payroll_actions:
        scope.require_manager()
        if actor.pk == leave_request.employee.user_id:
            raise PermissionDenied('You cannot modify payroll lock status for your own leave request.')
        if not scope.owner and not scope.branches.filter(pk=leave_request.branch_id).exists():
            raise PermissionDenied
    elif action in reviewer_actions:
        if actor.pk == leave_request.employee.user_id:
            raise PermissionDenied('You cannot review or approve your own leave request.')
        if not can_review_leave_request(scope, leave_request):
            raise PermissionDenied
    else:
        if actor.pk != leave_request.employee.user_id:
            raise PermissionDenied

    if action in ('reject', 'return', 'request_cancel', 'reject_cancel', 'payroll_correction') and not clean_reason:
        raise LeaveRequestError('A reason is required for this action.', {'reason': ['Reason is required.']})

    if action == 'delegate':
        if delegated_approver is None:
            raise LeaveRequestError('Choose a delegated approver.', {'delegated_approver_id': ['Approver is required.']})
        if delegated_approver.pk == leave_request.employee.user_id:
            raise PermissionDenied('You cannot delegate a leave request back to the requester.')

    try:
        with transaction.atomic():
            locked = LeaveRequest.objects.select_for_update().select_related(
                'organization', 'employee__user', 'leave_type', 'branch'
            ).get(pk=leave_request.pk)

            if expected_version is not None and locked.version != expected_version:
                raise ConcurrencyConflictError('This leave request was updated by another action. Refresh and retry.')

            old_status = locked.status
            year_amounts = year_amounts_from_request(locked)
            now = timezone.now()
            updates = {'version': F('version') + 1, 'updated_at': now}
            event_action = action
            event_meta = {}

            if action == 'approve':
                if locked.status != 'pending':
                    raise LeaveRequestError('Only pending leave requests can be approved.')
                commit_pending_to_used(
                    locked.employee,
                    locked.leave_type,
                    year_amounts,
                    reference_code=f'LEAVE-{locked.pk}',
                    reason=clean_reason or f'Approved leave ({locked.start_date} to {locked.end_date})',
                    actor=actor,
                )
                updates.update(
                    status='approved',
                    reviewed_by=actor,
                    reviewed_at=now,
                    decision_reason=clean_reason,
                )
                to_status = 'approved'
                event_action = 'approved'

            elif action == 'reject':
                if locked.status != 'pending':
                    raise LeaveRequestError('Only pending leave requests can be rejected.')
                release_pending_leave(locked.employee, locked.leave_type, year_amounts)
                updates.update(
                    status='rejected',
                    reviewed_by=actor,
                    reviewed_at=now,
                    decision_reason=clean_reason,
                )
                to_status = 'rejected'
                event_action = 'rejected'

            elif action == 'return':
                if locked.status != 'pending':
                    raise LeaveRequestError('Only pending leave requests can be returned for correction.')
                release_pending_leave(locked.employee, locked.leave_type, year_amounts)
                updates.update(
                    status='returned',
                    reviewed_by=actor,
                    reviewed_at=now,
                    decision_reason=clean_reason,
                )
                to_status = 'returned'
                event_action = 'returned'

            elif action == 'withdraw':
                if locked.status not in ('pending', 'returned'):
                    raise LeaveRequestError('Only pending or returned leave requests can be withdrawn.')
                if locked.status == 'pending':
                    release_pending_leave(locked.employee, locked.leave_type, year_amounts)
                updates.update(
                    status='cancelled',
                    decision_reason=clean_reason or 'Withdrawn by employee',
                )
                to_status = 'cancelled'
                event_action = 'withdrawn'

            elif action == 'request_cancel':
                if locked.is_payroll_finalized:
                    raise LeaveRequestError(
                        'This leave is included in a finalized payroll period and cannot be cancelled normally. '
                        'Use the HR Payroll Correction workflow.'
                    )
                if locked.status != 'approved':
                    raise LeaveRequestError('Cancellation can only be requested for approved leave.')
                updates.update(
                    status='cancellation_requested',
                    decision_reason=clean_reason,
                )
                to_status = 'cancellation_requested'
                event_action = 'cancellation_requested'

            elif action == 'approve_cancel':
                if locked.is_payroll_finalized:
                    raise LeaveRequestError(
                        'This leave is included in a finalized payroll period and cannot be cancelled normally. '
                        'Use the HR Payroll Correction workflow.'
                    )
                if locked.status != 'cancellation_requested':
                    raise LeaveRequestError('Only cancellation-requested leave can have cancellation approved.')
                reverse_approved_leave(
                    locked.employee,
                    locked.leave_type,
                    year_amounts,
                    reference_code=f'LEAVE-{locked.pk}',
                    reason=clean_reason or f'Cancelled approved leave ({locked.start_date} to {locked.end_date})',
                    actor=actor,
                )
                updates.update(
                    status='cancelled',
                    reviewed_by=actor,
                    reviewed_at=now,
                    decision_reason=clean_reason or 'Cancellation approved',
                )
                to_status = 'cancelled'
                event_action = 'cancellation_approved'

            elif action == 'mark_payroll_finalized':
                if locked.status != 'approved':
                    raise LeaveRequestError('Only approved leave requests can be finalized for payroll.')
                if locked.is_payroll_finalized:
                    raise LeaveRequestError('This leave request is already marked as payroll finalized.')
                updates.update(
                    is_payroll_finalized=True,
                    payroll_finalized_at=now,
                    payroll_finalized_by=actor,
                    payroll_lock_note=clean_reason or 'Included in finalized payroll period',
                )
                to_status = 'approved'
                event_action = 'payroll_finalized'

            elif action == 'payroll_correction':
                if locked.status != 'approved' or not locked.is_payroll_finalized:
                    raise LeaveRequestError('Payroll correction applies only to approved payroll-finalized leave.')
                adj = Decimal('0.00')
                if adjustment_amount not in (None, ''):
                    try:
                        adj = _q2(adjustment_amount)
                    except (InvalidOperation, ValueError, TypeError):
                        raise LeaveRequestError(
                            'Enter a valid numeric payroll adjustment amount.',
                            {'adjustment_amount': ['Invalid number.']},
                        ) from None
                if adj != Decimal('0.00'):
                    record_ledger_transaction(
                        locked.employee,
                        locked.leave_type,
                        locked.start_date.year,
                        'adjustment',
                        adj,
                        f'HR Payroll Correction for Leave #{locked.pk}: {clean_reason}',
                        actor=actor,
                        reference_code=f'PAYROLL-CORR-{locked.pk}',
                        allow_override_negative=True,
                        as_of_date=locked.start_date,
                    )
                note_line = f'{clean_reason}' + (f' (Balance adjustment: {adj:+})' if adj != Decimal('0.00') else '')
                updates.update(payroll_lock_note=note_line)
                to_status = 'approved'
                event_action = 'payroll_correction'
                event_meta = {'adjustment_amount': str(adj)}

            elif action == 'reject_cancel':
                if locked.status != 'cancellation_requested':
                    raise LeaveRequestError('Only cancellation-requested leave can have cancellation rejected.')
                updates.update(
                    status='approved',
                    reviewed_by=actor,
                    reviewed_at=now,
                    decision_reason=clean_reason,
                )
                to_status = 'approved'
                event_action = 'cancellation_rejected'

            elif action == 'delegate':
                if locked.status not in ('pending', 'cancellation_requested'):
                    raise LeaveRequestError('Only pending or cancellation-requested leave can be delegated.')
                updates.update(delegated_approver=delegated_approver)
                to_status = locked.status
                event_action = 'delegated'
                event_meta = {
                    'delegated_approver_id': delegated_approver.pk,
                    'delegated_approver_name': delegated_approver.get_full_name() or delegated_approver.username,
                }

            updated = LeaveRequest.objects.filter(pk=locked.pk, version=locked.version).update(**updates)
            if updated != 1:
                raise ConcurrencyConflictError('This leave request changed concurrently. Refresh and retry.')

            locked.refresh_from_db()
            LeaveEvent.objects.create(
                organization=locked.organization,
                leave_request=locked,
                actor=actor,
                action=event_action,
                from_status=old_status,
                to_status=to_status,
                reason=clean_reason,
                metadata=event_meta,
            )
    except ConcurrencyConflictError:
        raise
    except (InsufficientBalanceError, LeaveLedgerError) as err:
        raise LeaveRequestError(err.message, err.fields) from None

    return locked


def approved_full_day_leave_employee_ids(organization, day):
    """Return IDs of employees with approved full-day leave covering `day`."""
    return LeaveRequest.objects.filter(
        organization=organization,
        status='approved',
        duration_type='full_day',
        start_date__lte=day,
        end_date__gte=day,
    ).values_list('employee_id', flat=True)
