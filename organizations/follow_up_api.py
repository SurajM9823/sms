"""Scheduled inquiry actions and outcome-required completion; no SMS dispatch."""
import hashlib
import json
from datetime import timedelta
from django import forms
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Q, F
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .models import Inquiry, Customer, CustomerActivity, FollowUp, FollowUpChange
from .workspace_api import endpoint, body, valid, paginate, integer, InvalidRequest, filtered_branch, dates


def can_work(scope, inquiry, follow_up=None):
    if scope.owner:
        return True
    if inquiry.branch_id != scope.user.branch_id:
        return False
    people = [inquiry.registered_by_id]
    employee = follow_up.assigned_employee if follow_up else inquiry.assigned_employee
    if employee:
        people.append(employee.user_id)
    if not follow_up or not follow_up.assigned_employee_id:
        people.extend(e.user_id for e in inquiry.assigned_employees.all())
    if follow_up:
        people.append(follow_up.created_by_id)
    return scope.manage_employees or scope.user.pk in people


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


class ScheduleForm(forms.ModelForm):
    request_id = forms.UUIDField()

    def clean(self):
        values=super().clean()
        start,end=values.get('due_at'),values.get('calendar_end')
        if start and end and (end<=start or end>start+timedelta(days=31)):
            self.add_error('calendar_end','End must be after start and within 31 days.')
        return values

    class Meta:
        model = FollowUp
        fields = ['action', 'due_at', 'priority', 'assigned_employee', 'notes','calendar_end']

    def __init__(self, *args, scope, inquiry, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['assigned_employee'].queryset = scope.employees.filter(user__is_active=True, user__branch_id=inquiry.branch_id, user__branch__status='Active')

    def clean_due_at(self):
        value = self.cleaned_data['due_at']
        if value <= timezone.now():
            raise forms.ValidationError('Choose a future follow-up date and time.')
        return value


class CompletionForm(forms.Form):
    outcome = forms.ChoiceField(choices=FollowUp.OUTCOMES)
    outcome_notes = forms.CharField(max_length=2000)
    version = forms.IntegerField(min_value=0)


class ChangeForm(forms.Form):
    request_id = forms.UUIDField()
    version = forms.IntegerField(min_value=0)
    reason = forms.CharField(max_length=2000)


class RescheduleForm(ChangeForm):
    due_at = forms.DateTimeField()

    def clean_due_at(self):
        value = self.cleaned_data['due_at']
        if value <= timezone.now():
            raise forms.ValidationError('Choose a future follow-up date and time.')
        return value


def queryset(scope):
    return FollowUp.objects.filter(inquiry__customer__organization=scope.organization).select_related(
        'inquiry__customer', 'inquiry__branch', 'inquiry__assigned_employee__user', 'assigned_employee__user', 'created_by', 'completed_by', 'cancelled_by')


def serialize(row, scope):
    return {'id': row.pk, 'inquiry_id': row.inquiry_id, 'customer_id': row.inquiry.customer_id,
            'customer_name': row.inquiry.customer.name, 'customer_mobile': row.inquiry.customer.mobile,
            'branch': {'id': row.inquiry.branch_id, 'name': row.inquiry.branch.name},
            'action': row.action, 'due_at': row.due_at.isoformat(), 'calendar_end':row.calendar_end.isoformat() if row.calendar_end else None, 'priority': row.priority, 'notes': row.notes,
            'assigned_employee': {'id': row.assigned_employee_id, 'name': row.assigned_employee.user.get_full_name() or row.assigned_employee.user.username} if row.assigned_employee else None,
            'status': row.status, 'overdue': row.status == 'Pending' and row.due_at < timezone.now(),
            'outcome': row.outcome, 'outcome_notes': row.outcome_notes,
            'created_by': row.created_by.get_full_name() or row.created_by.username if row.created_by else 'Former user',
            'completed_by': row.completed_by.get_full_name() or row.completed_by.username if row.completed_by else None,
            'completed_at': row.completed_at.isoformat() if row.completed_at else None,
            'previous_id': row.previous_id, 'version': row.version,
            'cancelled_by': row.cancelled_by.get_full_name() or row.cancelled_by.username if row.cancelled_by else None,
            'cancelled_at': row.cancelled_at.isoformat() if row.cancelled_at else None,
            'cancellation_reason': row.cancellation_reason,
            'can_complete': row.status == 'Pending' and can_work(scope, row.inquiry, row),
            'can_reschedule': row.status == 'Pending' and can_work(scope, row.inquiry, row) and row.inquiry.customer.status == 'Active',
            'can_cancel': row.status == 'Pending' and can_work(scope, row.inquiry, row)}


def require_work(scope, inquiry, row=None):
    if not can_work(scope, inquiry, row):
        raise PermissionDenied
    if inquiry.branch.status != 'Active':
        raise InvalidRequest('This inquiry branch is inactive.')


def save_schedule(form, inquiry, user, digest, previous=None):
    row = form.save(commit=False)
    row.inquiry = inquiry
    row.created_by = user
    row.request_id = form.cleaned_data['request_id']
    row.request_fingerprint = digest
    row.previous = previous
    row.save()
    return row


@endpoint(['GET', 'POST'])
def follow_ups(request):
    scope = request.scope
    if request.method == 'GET':
        rows = filtered_branch(request, queryset(scope), 'inquiry__branch_id')
        for key, field in [('inquiry', 'inquiry_id'), ('customer', 'inquiry__customer_id'), ('employee', 'assigned_employee_id')]:
            value = request.GET.get(key)
            if value and value != 'all':
                rows = rows.filter(**{field: integer(value, key)})
        status = request.GET.get('status', 'Pending')
        if status == 'Overdue':
            rows = rows.filter(status='Pending', due_at__lt=timezone.now())
        elif status in ['Pending', 'Completed', 'Cancelled']:
            rows = rows.filter(status=status)
        elif status != 'all':
            raise InvalidRequest('Invalid follow-up status.')
        priority = request.GET.get('priority', 'all')
        if priority != 'all':
            if priority not in ['High', 'Medium', 'Low']:
                raise InvalidRequest('Invalid follow-up priority.')
            rows = rows.filter(priority=priority)
        rows = dates(request, rows, 'due_at__date')
        search = request.GET.get('search', '').strip()
        if search:
            rows = rows.filter(Q(inquiry__customer__name__icontains=search) | Q(inquiry__customer__mobile__icontains=search) | Q(notes__icontains=search))
        return paginate(request, rows, lambda row: serialize(row, scope))
    data = body(request)
    inquiry = get_object_or_404(Inquiry.objects.select_related('branch', 'assigned_employee__user'),
                                pk=integer(data.get('inquiry'), 'inquiry'), customer__organization=scope.organization)
    require_work(scope, inquiry)
    request_id = forms.UUIDField().clean(data.get('request_id'))
    digest = fingerprint(data)
    previous = queryset(scope).filter(inquiry=inquiry, request_id=request_id).first()
    if previous:
        if previous.request_fingerprint != digest or previous.created_by_id != request.user.pk:
            raise InvalidRequest('This follow-up reference has already been used with different details.')
        return JsonResponse(serialize(previous, scope))
    if inquiry.customer.status != 'Active':
        raise InvalidRequest('Activate the customer before scheduling new work.')
    if inquiry.status == 'Lost':
        raise InvalidRequest('Reopen the inquiry before scheduling new work.')
    form = valid(ScheduleForm(data, scope=scope, inquiry=inquiry))
    from .calendar_api import end_time
    end_time(form.cleaned_data['due_at'],form.cleaned_data.get('calendar_end'))
    try:
        with transaction.atomic():
            row = save_schedule(form, inquiry, request.user, digest)
    except IntegrityError:
        previous = queryset(scope).filter(inquiry=inquiry, request_id=request_id).first()
        if previous and previous.request_fingerprint == digest and previous.created_by_id == request.user.pk:
            return JsonResponse(serialize(previous, scope))
        raise InvalidRequest('This follow-up conflicts with a saved request. Refresh and retry.')
    return JsonResponse(serialize(queryset(scope).get(pk=row.pk), scope), status=201)


@endpoint(['POST'])
def complete(request, pk):
    scope = request.scope
    row = get_object_or_404(queryset(scope), pk=pk)
    require_work(scope, row.inquiry, row)
    data = body(request)
    completion = valid(CompletionForm(data))
    if row.status == 'Completed':
        # A lost-response retry does not overwrite history or schedule again.
        if row.completion_fingerprint == fingerprint(data) and row.completed_by_id == request.user.pk:
            return JsonResponse(serialize(row, scope))
        raise InvalidRequest('This follow-up is already completed. Its recorded outcome cannot be replaced.')
    if row.status != 'Pending':
        raise InvalidRequest('Only pending follow-ups can be completed. Refresh to see the latest status.')
    next_data = data.get('next_follow_up')
    next_form = None
    if next_data is not None:
        if not isinstance(next_data, dict):
            raise InvalidRequest('Provide valid next follow-up details.')
        if row.inquiry.customer.status != 'Active':
            raise InvalidRequest('Activate the customer before scheduling new work.')
        if row.inquiry.status == 'Lost':
            raise InvalidRequest('Reopen the inquiry before scheduling another follow-up.')
        next_form = valid(ScheduleForm(next_data, scope=scope, inquiry=row.inquiry))
    with transaction.atomic():
        now = timezone.now()
        changed = FollowUp.objects.filter(pk=row.pk, status='Pending', version=completion.cleaned_data['version']).update(status='Completed', outcome=completion.cleaned_data['outcome'],
                    outcome_notes=completion.cleaned_data['outcome_notes'], completed_by=request.user, completed_at=now, completion_fingerprint=fingerprint(data), version=F('version') + 1)
        if not changed:
            raise InvalidRequest('This follow-up changed since you opened it. Refresh follow-ups before trying again.')
        from .notifications import emit, supervisors
        recipients = list(supervisors(row.inquiry.branch))
        if row.assigned_employee_id: recipients.append(row.assigned_employee.user)
        emit(row.inquiry.customer.organization, recipients, f'followup-complete:{row.pk}', 'followup_completed',
            f'Follow-up completed: {row.inquiry.customer.name}',
            f"{row.action}: {completion.cleaned_data['outcome']}\n{completion.cleaned_data['outcome_notes']}",
            f'/customers/{row.inquiry.customer_id}/followups', request.user.pk)
        if next_form:
            save_schedule(next_form, row.inquiry, request.user, fingerprint(next_data), previous=row)
        CustomerActivity.objects.create(customer=row.inquiry.customer, inquiry=row.inquiry, branch=row.inquiry.branch,
            recorded_by=request.user, is_initial=False, activity_type='Follow-up completed', occurred_at=now,
            notes=f"{row.action}: {completion.cleaned_data['outcome']}\n{completion.cleaned_data['outcome_notes']}")
    return JsonResponse(serialize(queryset(scope).get(pk=pk), scope))


def change(request, pk, kind):
    scope = request.scope
    row = get_object_or_404(queryset(scope), pk=pk)
    require_work(scope, row.inquiry, row)
    data = body(request)
    request_id = forms.UUIDField().clean(data.get('request_id'))
    digest = fingerprint({'kind': kind, 'data': data})
    previous = row.changes.filter(request_id=request_id).first()
    if previous:
        if previous.request_fingerprint != digest or previous.changed_by_id != request.user.pk:
            raise InvalidRequest('This change reference has already been used with different details.')
        return JsonResponse(serialize(row, scope))
    form = valid((RescheduleForm if kind == 'Rescheduled' else ChangeForm)(data))
    if row.status != 'Pending':
        raise InvalidRequest('Only pending follow-ups can be rescheduled or cancelled.')
    if row.version != form.cleaned_data['version']:
        raise InvalidRequest('This follow-up changed since you opened it. Refresh follow-ups before trying again.')
    if kind == 'Rescheduled' and row.inquiry.customer.status != 'Active':
        raise InvalidRequest('Activate the customer before rescheduling work.')
    due_at = form.cleaned_data.get('due_at', row.due_at)
    from .calendar_api import end_time
    proposed=data.get('calendar_end') if 'calendar_end' in data else row.calendar_end+(due_at-row.due_at) if row.calendar_end else None
    new_end=end_time(due_at,proposed) if kind=='Rescheduled' else row.calendar_end
    if kind == 'Rescheduled' and due_at == row.due_at and new_end==row.calendar_end:
        raise InvalidRequest('Choose a different follow-up date and time.')
    try:
        with transaction.atomic():
            updates = {'version': F('version') + 1}
            if kind == 'Cancelled':
                updates.update(status='Cancelled', cancelled_at=timezone.now(), cancelled_by=request.user,
                               cancellation_reason=form.cleaned_data['reason'])
            else:
                updates['due_at'] = due_at
                updates['calendar_end']=new_end
            changed = FollowUp.objects.filter(pk=row.pk, status='Pending', version=form.cleaned_data['version']).update(**updates)
            if not changed:
                raise InvalidRequest('This follow-up changed since you opened it. Refresh follow-ups before trying again.')
            FollowUpChange.objects.create(follow_up=row, kind=kind, old_due_at=row.due_at, new_due_at=due_at,
                old_calendar_end=row.calendar_end,new_calendar_end=updates.get('calendar_end',row.calendar_end),
                old_status=row.status, new_status='Cancelled' if kind == 'Cancelled' else row.status,
                reason=form.cleaned_data['reason'], changed_by=request.user, request_id=request_id, request_fingerprint=digest)
            CustomerActivity.objects.create(customer=row.inquiry.customer, inquiry=row.inquiry, branch=row.inquiry.branch,
                recorded_by=request.user, is_initial=False, activity_type=f'Follow-up {kind.lower()}', occurred_at=timezone.now(),
                notes=f"Follow-up #{row.pk} - {row.action}\n{form.cleaned_data['reason']}")
    except IntegrityError:
        previous = row.changes.filter(request_id=request_id).first()
        if not previous or previous.request_fingerprint != digest or previous.changed_by_id != request.user.pk:
            raise InvalidRequest('This change conflicts with a saved request. Refresh follow-ups and retry.')
    return JsonResponse(serialize(queryset(scope).get(pk=pk), scope))


@endpoint(['POST'])
def reschedule(request, pk):
    return change(request, pk, 'Rescheduled')


@endpoint(['POST'])
def cancel(request, pk):
    return change(request, pk, 'Cancelled')


@endpoint(['GET'])
def history(request, pk):
    row = get_object_or_404(queryset(request.scope), pk=pk)
    return paginate(request, row.changes.select_related('changed_by'), lambda item: {
        'id': item.pk, 'kind': item.kind, 'old_due_at': item.old_due_at.isoformat(), 'new_due_at': item.new_due_at.isoformat(),
        'old_calendar_end':item.old_calendar_end.isoformat() if item.old_calendar_end else None,
        'new_calendar_end':item.new_calendar_end.isoformat() if item.new_calendar_end else None,
        'old_status': item.old_status, 'new_status': item.new_status, 'reason': item.reason,
        'changed_by': item.changed_by.get_full_name() or item.changed_by.username if item.changed_by else 'Former user',
        'changed_at': item.changed_at.isoformat(),
    })
