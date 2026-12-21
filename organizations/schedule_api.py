"""Server-side work schedule and holiday management with reusable working-day rules."""
import re
from datetime import date
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .models import Branch, Holiday, WEEKDAY_CODES, WorkSchedule
from .workspace_api import InvalidRequest, body, dates, endpoint, integer, paginate
from .workspace_exports import export_response

WEEKDAY_LABELS = {
    'mon': 'Monday',
    'tue': 'Tuesday',
    'wed': 'Wednesday',
    'thu': 'Thursday',
    'fri': 'Friday',
    'sat': 'Saturday',
    'sun': 'Sunday',
}
DISPLAY_WEEKDAY_ORDER = ('sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat')
TIME_RE = re.compile(r'^([01]\d|2[0-3]):[0-5]\d$')


def weekday_code_for_date(day):
    """Return canonical weekday code ('mon'..'sun') for a Python date."""
    return WEEKDAY_CODES[day.weekday()]


def _user_summary(user):
    if not user:
        return None
    return {
        'id': user.pk,
        'name': user.get_full_name() or user.username,
        'username': user.username,
    }


def _parse_hhmm(value, label):
    if not isinstance(value, str) or not TIME_RE.match(value.strip()):
        raise InvalidRequest(f'{label} must use HH:MM (24-hour) format.')
    return value.strip()


def _parse_weekly_off_days(value):
    if not isinstance(value, list):
        raise InvalidRequest('Weekly off days must be a list of weekday codes.')
    invalid = [item for item in value if not isinstance(item, str) or item not in WEEKDAY_CODES]
    if invalid:
        raise InvalidRequest('Choose valid weekday codes (sun, mon, tue, wed, thu, fri, sat).')
    seen = set(value)
    return [code for code in WEEKDAY_CODES if code in seen]


def _parse_date(value, label='date'):
    if not isinstance(value, str):
        raise InvalidRequest(f'Provide a valid {label} in YYYY-MM-DD format.')
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise InvalidRequest(f'Use YYYY-MM-DD format for {label}.') from None


def serialize_schedule(row, scope_type=None):
    return {
        'id': row.pk,
        'scope': 'branch' if row.branch_id else 'organization',
        'branch': {'id': row.branch_id, 'name': row.branch.name} if row.branch_id else None,
        'weekly_off_days': list(row.weekly_off_days or []),
        'daily_report_deadline_enabled': row.daily_report_deadline_enabled,
        'daily_report_deadline_time': row.daily_report_deadline_time,
        'auto_birthday_sms_time': row.auto_birthday_sms_time,
        'is_active': row.is_active,
        'exists': True,
        'created_at': row.created_at.isoformat(),
        'updated_at': row.updated_at.isoformat(),
        'updated_by': _user_summary(row.updated_by),
    }


def default_schedule_payload(branch=None):
    return {
        'id': None,
        'scope': 'branch' if branch else 'organization',
        'branch': {'id': branch.pk, 'name': branch.name} if branch else None,
        'weekly_off_days': [],
        'daily_report_deadline_enabled': True,
        'daily_report_deadline_time': '18:00',
        'auto_birthday_sms_time': '09:00',
        'is_active': True,
        'exists': False,
        'created_at': None,
        'updated_at': None,
        'updated_by': None,
    }


def serialize_holiday(row):
    return {
        'id': row.pk,
        'scope': 'branch' if row.branch_id else 'organization',
        'scope_label': row.branch.name if row.branch_id else 'All branches (Organization-wide)',
        'branch': {'id': row.branch_id, 'name': row.branch.name} if row.branch_id else None,
        'date': row.date.isoformat(),
        'name': row.name,
        'is_active': row.is_active,
        'created_at': row.created_at.isoformat(),
        'updated_at': row.updated_at.isoformat(),
        'created_by': _user_summary(row.created_by),
        'updated_by': _user_summary(row.updated_by),
    }


def resolve_effective_schedule(organization, branch=None):
    """Resolve the active schedule for an organization or a specific branch."""
    filter_q = Q(branch__isnull=True) | Q(branch=branch) if branch else Q(branch__isnull=True)
    rows = list(
        WorkSchedule.objects.filter(organization=organization)
        .filter(filter_q)
        .select_related('branch', 'updated_by')
    )
    org_row = next((r for r in rows if r.branch_id is None), None)
    branch_row = next((r for r in rows if branch and r.branch_id == branch.pk), None)

    if branch_row and branch_row.is_active:
        source = 'branch'
        active = branch_row
    elif org_row and org_row.is_active:
        source = 'organization'
        active = org_row
    else:
        source = 'default'
        active = None

    return {
        'source': source,
        'branch': {'id': branch.pk, 'name': branch.name} if branch else None,
        'weekly_off_days': list(active.weekly_off_days or []) if active else [],
        'is_active': active.is_active if active else False,
        'daily_report_deadline_enabled': (
            active.daily_report_deadline_enabled if active
            else (org_row.daily_report_deadline_enabled if org_row else True)
        ),
        'daily_report_deadline_time': (
            active.daily_report_deadline_time if active
            else (org_row.daily_report_deadline_time if org_row else '18:00')
        ),
        'auto_birthday_sms_time': (
            active.auto_birthday_sms_time if active
            else (org_row.auto_birthday_sms_time if org_row else '09:00')
        ),
        'updated_at': active.updated_at.isoformat() if active else None,
        'updated_by': _user_summary(active.updated_by) if active else None,
    }


def day_schedule_status(organization, branch=None, day=None):
    """Evaluate working-day, weekly-off, and holiday status for a given date."""
    target_day = day or timezone.localdate()
    effective = resolve_effective_schedule(organization, branch=branch)
    day_code = weekday_code_for_date(target_day)

    holiday_qs = Holiday.objects.filter(organization=organization, date=target_day, is_active=True)
    branch_holiday = holiday_qs.filter(branch=branch).select_related('branch').first() if branch else None
    org_holiday = holiday_qs.filter(branch__isnull=True).first()
    holiday = branch_holiday or org_holiday

    is_weekly_off = day_code in effective['weekly_off_days']
    is_holiday = holiday is not None

    reasons = []
    if is_holiday:
        scope_text = f'{holiday.branch.name}' if holiday.branch_id else 'Organization-wide'
        reasons.append(f'Holiday: {holiday.name} ({scope_text})')
    if is_weekly_off:
        reasons.append(f'Weekly off ({WEEKDAY_LABELS[day_code]})')

    return {
        'date': target_day.isoformat(),
        'weekday_code': day_code,
        'weekday_label': WEEKDAY_LABELS[day_code],
        'is_working_day': not is_holiday and not is_weekly_off,
        'is_holiday': is_holiday,
        'is_weekly_off': is_weekly_off,
        'holiday': serialize_holiday(holiday) if holiday else None,
        'reason': ' · '.join(reasons) if reasons else 'Working day',
    }


def non_working_branch_ids_for_day(organization, branch_ids, day):
    """Return branch IDs in branch_ids that are off on `day` due to holiday or weekly off."""
    ids = list({bid for bid in branch_ids if bid is not None})
    if not ids:
        return set()

    if Holiday.objects.filter(organization=organization, branch__isnull=True, date=day, is_active=True).exists():
        return set(ids)

    non_working = set(
        Holiday.objects.filter(organization=organization, branch_id__in=ids, date=day, is_active=True)
        .values_list('branch_id', flat=True)
    )
    remaining = [bid for bid in ids if bid not in non_working]
    if not remaining:
        return non_working

    day_code = weekday_code_for_date(day)
    org_schedule = WorkSchedule.objects.filter(
        organization=organization, branch__isnull=True, is_active=True
    ).first()
    org_off = bool(org_schedule and day_code in (org_schedule.weekly_off_days or []))
    branch_overrides = {
        row.branch_id: row
        for row in WorkSchedule.objects.filter(
            organization=organization, branch_id__in=remaining, is_active=True
        )
    }
    for bid in remaining:
        override = branch_overrides.get(bid)
        if override is not None:
            if day_code in (override.weekly_off_days or []):
                non_working.add(bid)
        elif org_off:
            non_working.add(bid)

    return non_working


def _resolve_target_branch_for_read(scope, raw_branch):
    if not scope.owner:
        if raw_branch and raw_branch not in ('all', ''):
            return get_object_or_404(scope.branches, pk=integer(raw_branch, 'branch'))
        return scope.branch
    if raw_branch and raw_branch not in ('all', 'org', ''):
        return get_object_or_404(scope.branches, pk=integer(raw_branch, 'branch'))
    return None


def _resolve_schedule_target_for_write(scope, data):
    raw_branch = data.get('branch')
    if raw_branch in (None, '', 'org'):
        scope.require_permission('manage_schedule', organization=True)
        return None
    if raw_branch not in (None, '', 'org'):
        branch_id = integer(raw_branch, 'branch')
        scope.require_permission('manage_schedule', branch_id)
    return get_object_or_404(scope.branches, pk=integer(raw_branch, 'branch'))


def _resolve_holiday_branch_for_write(scope, raw_branch):
    if not scope.owner:
        if raw_branch in (None, '', 'org', 'all'):
            raise PermissionDenied
        branch_id = integer(raw_branch, 'branch')
        scope.require_permission('manage_schedule', branch_id)
        return get_object_or_404(scope.organization.branches, pk=branch_id)
    if raw_branch in (None, '', 'org'):
        return None
    return get_object_or_404(scope.organization.branches, pk=integer(raw_branch, 'branch'))


@endpoint(['GET'])
def effective_schedule(request):
    scope = request.scope
    target_branch = _resolve_target_branch_for_read(scope, request.GET.get('branch'))
    org_row = WorkSchedule.objects.filter(organization=scope.organization, branch__isnull=True).select_related('updated_by').first()
    branch_row = (
        WorkSchedule.objects.filter(organization=scope.organization, branch=target_branch)
        .select_related('branch', 'updated_by')
        .first()
        if target_branch else None
    )
    branch_overrides = WorkSchedule.objects.filter(
        organization=scope.organization,
        branch__in=scope.branches,
    ).select_related('branch', 'updated_by').order_by('branch__name', 'pk')

    return JsonResponse({
        'effective': resolve_effective_schedule(scope.organization, branch=target_branch),
        'organization_schedule': serialize_schedule(org_row) if org_row else default_schedule_payload(),
        'branch_schedule': serialize_schedule(branch_row) if branch_row else None,
        'branch_schedules': [serialize_schedule(row) for row in branch_overrides],
        'today_status': day_schedule_status(scope.organization, branch=target_branch),
        'permissions': {
            'can_manage_org': scope.has_permission('manage_schedule', organization=True),
            'can_manage_branch': scope.has_permission('manage_schedule'),
            'manageable_branch_ids': [b.pk for b in scope.branches] if scope.has_permission('manage_schedule') else [],
        },
        'weekdays': [{'code': code, 'label': WEEKDAY_LABELS[code]} for code in DISPLAY_WEEKDAY_ORDER],
    })


@endpoint(['GET', 'PATCH'])
def schedules(request):
    scope = request.scope
    if request.method == 'GET':
        rows = WorkSchedule.objects.filter(organization=scope.organization).filter(
            Q(branch__isnull=True) | Q(branch__in=scope.branches)
        ).select_related('branch', 'updated_by').order_by('branch_id', 'pk')
        return JsonResponse({'results': [serialize_schedule(row) for row in rows]})

    scope.require_permission('manage_schedule')
    data = body(request)
    branch = _resolve_schedule_target_for_write(scope, data)

    with transaction.atomic():
        row, _ = WorkSchedule.objects.get_or_create(
            organization=scope.organization,
            branch=branch,
            defaults={'updated_by': request.user},
        )

        if 'weekly_off_days' in data:
            row.weekly_off_days = _parse_weekly_off_days(data['weekly_off_days'])
        if 'is_active' in data:
            if not isinstance(data['is_active'], bool):
                raise InvalidRequest('is_active must be true or false.')
            row.is_active = data['is_active']
        if 'daily_report_deadline_enabled' in data:
            if not isinstance(data['daily_report_deadline_enabled'], bool):
                raise InvalidRequest('daily_report_deadline_enabled must be true or false.')
            row.daily_report_deadline_enabled = data['daily_report_deadline_enabled']
        if 'daily_report_deadline_time' in data:
            row.daily_report_deadline_time = _parse_hhmm(
                data['daily_report_deadline_time'], 'Daily report deadline time'
            )
        if 'auto_birthday_sms_time' in data:
            row.auto_birthday_sms_time = _parse_hhmm(
                data['auto_birthday_sms_time'], 'Auto birthday SMS time'
            )

        row.updated_by = request.user
        row.full_clean()
        row.save()

    return JsonResponse({
        'schedule': serialize_schedule(row),
        'effective': resolve_effective_schedule(scope.organization, branch=branch),
    })


def _visible_holidays(scope):
    return Holiday.objects.filter(organization=scope.organization).filter(
        Q(branch__isnull=True) | Q(branch__in=scope.branches)
    ).select_related('branch', 'created_by', 'updated_by').order_by('date', 'branch_id', 'pk')


@endpoint(['GET', 'POST'])
def holidays(request):
    scope = request.scope
    if request.method == 'GET':
        queryset = _visible_holidays(scope)
        branch_filter = request.GET.get('branch')
        if branch_filter == 'org':
            queryset = queryset.filter(branch__isnull=True)
        elif branch_filter and branch_filter != 'all':
            branch_obj = get_object_or_404(scope.branches, pk=integer(branch_filter, 'branch'))
            queryset = queryset.filter(branch=branch_obj)

        status_filter = request.GET.get('status')
        if status_filter and status_filter != 'all':
            if status_filter not in ('active', 'inactive'):
                raise InvalidRequest('Invalid holiday status filter.')
            queryset = queryset.filter(is_active=(status_filter == 'active'))

        year_param = request.GET.get('year')
        if year_param:
            queryset = queryset.filter(date__year=integer(year_param, 'year', minimum=1970, maximum=2100))

        queryset = dates(request, queryset, 'date')
        search = request.GET.get('search', '').strip()
        if search:
            queryset = queryset.filter(Q(name__icontains=search) | Q(branch__name__icontains=search))

        if request.GET.get('format') in ('csv', 'xlsx', 'print'):
            return export_response(
                request,
                'Holidays',
                ['Date', 'Holiday Name', 'Scope', 'Status'],
                (
                    [
                        row.date,
                        row.name,
                        row.branch.name if row.branch_id else 'All branches (Organization-wide)',
                        'Active' if row.is_active else 'Inactive',
                    ]
                    for row in queryset
                ),
            )
        return paginate(request, queryset, serialize_holiday)

    scope.require_permission('manage_schedule')
    data = body(request)
    branch_obj = _resolve_holiday_branch_for_write(scope, data.get('branch'))
    holiday_date = _parse_date(data.get('date'), 'holiday date')
    name = data.get('name')
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 150:
        raise InvalidRequest('Enter a holiday name of 1-150 characters.', {'name': ['Enter a holiday name of 1-150 characters.']})
    is_active = data.get('is_active', True)
    if not isinstance(is_active, bool):
        raise InvalidRequest('is_active must be true or false.')

    duplicate_qs = Holiday.objects.filter(organization=scope.organization, date=holiday_date)
    duplicate_qs = duplicate_qs.filter(branch=branch_obj) if branch_obj else duplicate_qs.filter(branch__isnull=True)
    if duplicate_qs.exists():
        raise InvalidRequest(
            'A holiday already exists on this date for this scope.',
            {'date': ['A holiday already exists on this date for this scope.']},
        )

    with transaction.atomic():
        row = Holiday(
            organization=scope.organization,
            branch=branch_obj,
            date=holiday_date,
            name=name.strip(),
            is_active=is_active,
            created_by=request.user,
            updated_by=request.user,
        )
        row.full_clean()
        row.save()
    return JsonResponse(serialize_holiday(row), status=201)


@endpoint(['GET', 'PATCH', 'DELETE'])
def holiday_detail(request, pk):
    scope = request.scope
    row = get_object_or_404(_visible_holidays(scope), pk=pk)
    if request.method == 'GET':
        return JsonResponse(serialize_holiday(row))

    if row.branch_id is None:
        scope.require_permission('manage_schedule', organization=True)
    else:
        scope.require_permission('manage_schedule', row.branch_id)

    if request.method == 'DELETE':
        with transaction.atomic():
            row.delete()
        return JsonResponse({'deleted': True, 'id': pk})

    data = body(request)
    new_branch = row.branch
    if 'branch' in data:
        new_branch = _resolve_holiday_branch_for_write(scope, data.get('branch'))
    new_date = _parse_date(data['date'], 'holiday date') if 'date' in data else row.date
    if 'name' in data:
        name = data['name']
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 150:
            raise InvalidRequest('Enter a holiday name of 1-150 characters.', {'name': ['Enter a holiday name of 1-150 characters.']})
        new_name = name.strip()
    else:
        new_name = row.name

    if 'is_active' in data:
        if not isinstance(data['is_active'], bool):
            raise InvalidRequest('is_active must be true or false.')
        new_active = data['is_active']
    else:
        new_active = row.is_active

    duplicate_qs = Holiday.objects.filter(organization=scope.organization, date=new_date).exclude(pk=row.pk)
    duplicate_qs = duplicate_qs.filter(branch=new_branch) if new_branch else duplicate_qs.filter(branch__isnull=True)
    if duplicate_qs.exists():
        raise InvalidRequest(
            'A holiday already exists on this date for this scope.',
            {'date': ['A holiday already exists on this date for this scope.']},
        )

    with transaction.atomic():
        row.branch = new_branch
        row.date = new_date
        row.name = new_name
        row.is_active = new_active
        row.updated_by = request.user
        row.full_clean()
        row.save()
    return JsonResponse(serialize_holiday(row))


@endpoint(['POST'])
def import_local_settings(request):
    """Safely import legacy LocalStorage schedule/holidays without overwriting server records."""
    scope = request.scope
    scope.require_permission('manage_schedule')
    data = body(request)

    if scope.has_permission('manage_schedule', organization=True):
        target_branch = get_object_or_404(scope.organization.branches, pk=integer(data['branch'], 'branch')) if data.get('branch') else None
    else:
        target_branch = get_object_or_404(scope.organization.branches, pk=integer(data.get('branch'), 'branch'))
        scope.require_permission('manage_schedule', target_branch.pk)

    schedule_input = data.get('schedule')
    holidays_input = data.get('holidays', [])
    if schedule_input is not None and not isinstance(schedule_input, dict):
        raise InvalidRequest('schedule must be an object.')
    if not isinstance(holidays_input, list) or len(holidays_input) > 500:
        raise InvalidRequest('holidays must be a list of up to 500 items.')

    schedule_imported = False
    schedule_skipped = False
    imported_holidays = 0
    skipped_holidays = 0
    created_holiday_ids = []

    with transaction.atomic():
        if schedule_input is not None:
            existing_schedule_qs = WorkSchedule.objects.filter(organization=scope.organization)
            existing_schedule = (
                existing_schedule_qs.filter(branch=target_branch).exists()
                if target_branch is not None
                else existing_schedule_qs.filter(branch__isnull=True).exists()
            )
            if existing_schedule:
                schedule_skipped = True
            else:
                weekly_off_days = _parse_weekly_off_days(schedule_input.get('weekly_off_days', []))
                deadline_enabled = schedule_input.get('daily_report_deadline_enabled', True)
                if not isinstance(deadline_enabled, bool):
                    raise InvalidRequest('daily_report_deadline_enabled must be true or false.')
                deadline_time = _parse_hhmm(
                    schedule_input.get('daily_report_deadline_time', '18:00'),
                    'Daily report deadline time',
                )
                birthday_time = _parse_hhmm(
                    schedule_input.get('auto_birthday_sms_time', '09:00'),
                    'Auto birthday SMS time',
                )
                row = WorkSchedule(
                    organization=scope.organization,
                    branch=target_branch,
                    weekly_off_days=weekly_off_days,
                    daily_report_deadline_enabled=deadline_enabled,
                    daily_report_deadline_time=deadline_time,
                    auto_birthday_sms_time=birthday_time,
                    is_active=True,
                    updated_by=request.user,
                )
                row.full_clean()
                row.save()
                schedule_imported = True

        for item in holidays_input:
            if not isinstance(item, dict):
                raise InvalidRequest('Each holiday must be an object with date and name.')
            h_date = _parse_date(item.get('date'), 'holiday date')
            h_name = item.get('name')
            if not isinstance(h_name, str) or not h_name.strip() or len(h_name.strip()) > 150:
                raise InvalidRequest('Each holiday name must be 1-150 characters.')

            exists_qs = Holiday.objects.filter(organization=scope.organization, date=h_date)
            exists = (
                exists_qs.filter(branch=target_branch).exists()
                if target_branch is not None
                else exists_qs.filter(branch__isnull=True).exists()
            )
            if exists:
                skipped_holidays += 1
                continue

            row = Holiday(
                organization=scope.organization,
                branch=target_branch,
                date=h_date,
                name=h_name.strip(),
                is_active=True,
                created_by=request.user,
                updated_by=request.user,
            )
            row.full_clean()
            row.save()
            imported_holidays += 1
            created_holiday_ids.append(row.pk)

    return JsonResponse({
        'schedule_imported': schedule_imported,
        'schedule_skipped': schedule_skipped,
        'imported_holidays': imported_holidays,
        'skipped_holidays': skipped_holidays,
        'created_holiday_ids': created_holiday_ids,
    })
