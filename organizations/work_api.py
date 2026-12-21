"""Branch-scoped work execution, issue reassignment, review and visit reporting."""
import hashlib
import json
from datetime import datetime, time, timedelta

from django import forms
from django.db import transaction
from django.db.models import F, Q
from django.http import JsonResponse, FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date

from .models import WorkItem, WorkEvent, WorkAttachment, Customer, Inquiry, Project, CustomerActivity, ProjectActivity, ProductCategory, FollowUp
from .visit_forms import meeting_data, people_text
from .workspace_api import endpoint, body, valid, paginate, integer, filtered_branch, dates, InvalidRequest
from .workspace_exports import export_response


def name(user):
    return user.get_full_name() or user.username if user else 'Former user'


def rows(scope):
    result = WorkItem.objects.filter(organization=scope.organization, branch__in=scope.branches).select_related(
        'customer', 'branch', 'project', 'assigned_employee__user', 'created_by').prefetch_related('assigned_employees__user', 'categories')
    if not scope.has_permission('manage_work'):
        result = result.filter(Q(assigned_employee__user=scope.user) | Q(assigned_employees__user=scope.user)).distinct()
    return result


def serialize(row, scope, detail=False):
    manager = scope.has_permission('manage_work')
    own = row.assigned_employee.user_id == scope.user.pk or any(e.user_id == scope.user.pk for e in row.assigned_employees.all())
    actions = []
    if row.status in ('Assigned', 'Returned') and (own or manager): actions.append('start')
    if row.status in ('Assigned', 'In Progress', 'Returned') and (own or manager): actions.append('submit')
    if row.status == 'Submitted' and manager:
        actions.append('return')
        submitter = row.events.filter(action='submit').order_by('-pk').values_list('actor_id', flat=True).first()
        if not own and submitter != scope.user.pk: actions.append('approve')
    if row.status not in ('Approved', 'Cancelled') and manager:
        actions.extend(['reassign', 'participants', 'reschedule', 'cancel'])
    from .map_locations import map_url
    data = {'id': row.pk, 'map_url': map_url(row.location, row.latitude, row.longitude), 'title': row.title, 'work_type': row.work_type, 'priority': row.priority,
            'branch': {'id': row.branch_id, 'name': row.branch.name},
            'customer': {'id': row.customer_id, 'name': row.customer.name, 'mobile': row.customer.mobile} if row.customer_id else None,
            'inquiry_id': row.inquiry_id, 'project': {'id': row.project_id, 'name': row.project.name} if row.project else None,
            'assigned_employee': {'id': row.assigned_employee_id, 'name': str(row.assigned_employee)},
            'assigned_employees': [{'id': e.pk, 'name': str(e)} for e in row.assigned_employees.all()] or [{'id': row.assigned_employee_id, 'name': str(row.assigned_employee)}],
            'categories': list(row.categories.values('id', 'name')),
            'created_by': name(row.created_by), 'due_at': row.due_at.isoformat(), 'calendar_end':row.calendar_end.isoformat() if row.calendar_end else None, 'location': row.location,
            'instructions': row.instructions, 'status': row.status, 'outcome': row.outcome,
            'met_contacts': row.met_contacts, 'discussed': row.discussed, 'latitude': str(row.latitude) if row.latitude is not None else None,
            'longitude': str(row.longitude) if row.longitude is not None else None,
            'next_action': row.next_action, 'next_date': row.next_date.isoformat() if row.next_date else None,
            'occurred_at': row.occurred_at.isoformat() if row.occurred_at else None, 'version': row.version,
            'overdue': row.due_at < timezone.now() and row.status not in ('Submitted', 'Approved', 'Cancelled'),
            'actions': actions, 'created_at': row.created_at.isoformat()}
    if detail:
        data['attachments'] = [{'id': a.pk, 'name': a.original_name, 'caption': a.caption, 'uploaded_by': name(a.uploaded_by), 'created_at': a.created_at.isoformat()} for a in row.attachments.select_related('uploaded_by')]
        data['history'] = [{'id': e.pk, 'action': e.action, 'notes': e.notes, 'actor': name(e.actor),
                            'snapshot': e.snapshot, 'created_at': e.created_at.isoformat()} for e in row.events.select_related('actor')]
    return data


class WorkForm(forms.ModelForm):
    request_id = forms.UUIDField()
    assigned_employees = forms.ModelMultipleChoiceField(queryset=WorkItem.objects.none(), required=False)

    class Meta:
        model = WorkItem
        fields = ['branch', 'customer', 'inquiry', 'project', 'title', 'work_type', 'priority',
                  'assigned_employee', 'assigned_employees', 'categories', 'due_at', 'location', 'latitude',
                  'longitude', 'instructions', 'request_id','calendar_end']

    def __init__(self, *args, scope, **kwargs):
        super().__init__(*args, **kwargs)
        self.scope = scope
        self.fields['branch'].queryset = scope.branches.filter(status='Active')
        self.fields['customer'].queryset = Customer.objects.filter(organization=scope.organization, status='Active')
        self.fields['inquiry'].queryset = Inquiry.objects.filter(customer__organization=scope.organization, branch__in=scope.branches)
        self.fields['project'].queryset = Project.objects.filter(organization=scope.organization, branch__in=scope.branches)
        self.fields['assigned_employee'].queryset = scope.employees.filter(user__is_active=True, user__branch__status='Active')
        self.fields['assigned_employees'].queryset = self.fields['assigned_employee'].queryset
        self.fields['categories'].queryset = ProductCategory.objects.filter(organization=scope.organization, active=True)

    def clean(self):
        data = super().clean()
        from .map_locations import location_coordinates
        point = location_coordinates(data.get('location', ''))
        if point and data.get('latitude') is None and data.get('longitude') is None:
            data['latitude'], data['longitude'] = point
        if (data.get('latitude') is None) != (data.get('longitude') is None):
            self.add_error('latitude', 'Provide both latitude and longitude.')
        for key, limit in [('latitude', 90), ('longitude', 180)]:
            if data.get(key) is not None and abs(data[key]) > limit:
                self.add_error(key, f'{key.title()} is outside its valid range.')
        if data.get('due_at') and data.get('calendar_end'):
            from .calendar_api import end_time
            end_time(data['due_at'],data['calendar_end'])
        customer, project, inquiry, branch, employee = [data.get(k) for k in ['customer', 'project', 'inquiry', 'branch', 'assigned_employee']]
        if not customer and project:
            customer = data['customer'] = project.customer
        if not customer and inquiry:
            customer = data['customer'] = inquiry.customer
        if data.get('work_type') == 'Project issue' and not project:
            self.add_error('project', 'Choose a project for a project issue.')
        if project and customer and project.customer_id != customer.pk: self.add_error('project', 'Project must belong to the selected customer.')
        if project and branch and project.branch_id != branch.pk: self.add_error('project', 'Project must belong to the selected branch.')
        if inquiry and customer and inquiry.customer_id != customer.pk: self.add_error('inquiry', 'Inquiry must belong to the selected customer.')
        if inquiry and branch and inquiry.branch_id != branch.pk: self.add_error('inquiry', 'Inquiry must belong to the selected branch.')
        if employee and branch and employee.user.branch_id != branch.pk: self.add_error('assigned_employee', 'Choose an active employee in this branch.')
        if employee and not self.scope.has_permission('manage_work') and employee.user_id != self.scope.user.pk:
            self.add_error('assigned_employee', 'You can register work only for yourself.')
        participants = list(data.get('assigned_employees', []))
        if branch and any(e.user.branch_id != branch.pk for e in participants): self.add_error('assigned_employees', 'Choose employees from the selected branch.')
        if not self.scope.has_permission('manage_work') and any(e.user_id != self.scope.user.pk for e in participants): self.add_error('assigned_employees', 'Only a manager can assign other employees.')
        return data


def event(row, action, user, notes):
    WorkEvent.objects.create(work=row, action=action, actor=user, notes=notes,
        snapshot={'status': row.status, 'employee_id': row.assigned_employee_id, 'employee': str(row.assigned_employee),
                  'employees': [{'id': e.pk, 'name': str(e)} for e in row.assigned_employees.all()],
                  'categories': list(row.categories.values('id', 'name')), 'met_contacts': row.met_contacts, 'discussed': row.discussed,
                  'location': row.location, 'latitude': str(row.latitude) if row.latitude is not None else None,
                  'longitude': str(row.longitude) if row.longitude is not None else None,
                  'due_at': row.due_at.isoformat(), 'calendar_end': row.calendar_end.isoformat() if row.calendar_end else None,
                  'outcome': row.outcome, 'next_action': row.next_action,
                  'next_date': str(row.next_date or ''), 'occurred_at': row.occurred_at.isoformat() if row.occurred_at else None})


def filtered(request):
    result = dates(request, filtered_branch(request, rows(request.scope), 'branch_id'), 'due_at__date')
    for key, field in [('status', 'status'), ('work_type', 'work_type'), ('priority', 'priority'),
                       ('customer', 'customer_id'), ('project', 'project_id'), ('employee', 'assigned_employee_id'), ('category', 'categories__pk')]:
        value = request.GET.get(key)
        if value and value != 'all':
            if key in ('customer', 'project', 'employee', 'category'): value = integer(value, key)
            if key == 'employee': result = result.filter(Q(assigned_employee_id=value) | Q(assigned_employees__pk=value)).distinct()
            else: result = result.filter(**{field: value}).distinct()
    if request.GET.get('overdue') == 'true': result = result.filter(due_at__lt=timezone.now()).exclude(status__in=['Submitted', 'Approved', 'Cancelled'])
    if request.GET.get('search'):
        q = request.GET['search'].strip()
        result = result.filter(Q(title__icontains=q) | Q(customer__name__icontains=q) | Q(customer__mobile__icontains=q) | Q(location__icontains=q) | Q(project__name__icontains=q) | Q(discussed__icontains=q) | Q(met_contacts__icontains=q) | Q(outcome__icontains=q))
    return result


@endpoint(['GET', 'POST'])
def work(request):
    scope = request.scope
    if request.method == 'GET':
        result = filtered(request)
        if request.GET.get('format'):
            return export_response(request, 'Work and project issues',
                ['Title', 'Type', 'Status', 'Priority', 'Customer', 'Mobile', 'Project', 'Employees', 'Products / categories', 'Branch', 'Due', 'Actual visit', 'Location', 'Latitude', 'Longitude', 'People met / phone', 'Discussed', 'Outcome', 'Next action', 'Next date'],
                ((r.title, r.work_type, r.status, r.priority, r.customer.name if r.customer_id else 'Internal task', r.customer.mobile if r.customer_id else '', r.project.name if r.project else '', ', '.join(str(e) for e in r.assigned_employees.all()) or str(r.assigned_employee), ', '.join(c.name for c in r.categories.all()), r.branch.name, r.due_at, r.occurred_at, r.location, r.latitude, r.longitude, people_text(r.met_contacts), r.discussed, r.outcome, r.next_action, r.next_date) for r in result))
        return paginate(request, result, lambda r: serialize(r, scope))
    data = body(request)
    request_id = forms.UUIDField().clean(data.get('request_id'))
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    previous = WorkItem.objects.filter(organization=scope.organization, request_id=request_id).first()
    if previous:
        if previous.created_by_id != request.user.pk or previous.request_fingerprint != digest:
            raise InvalidRequest('This request reference was already used with different work details.')
        return JsonResponse(serialize(get_object_or_404(rows(scope), pk=previous.pk), scope, True))
    form = valid(WorkForm(data, scope=scope))
    with transaction.atomic():
        row = form.save(commit=False)
        row.organization, row.created_by, row.request_fingerprint = scope.organization, request.user, digest
        row.save()
        form.save_m2m()
        row.assigned_employees.add(row.assigned_employee_id)
        event(row, 'Assigned', request.user, row.instructions)
        from .sms_automation import notify_work
        notify_work(row, 'work_assigned', f'work:{row.pk}:assigned:0')
    return JsonResponse(serialize(row, scope, True), status=201)


@endpoint(['GET', 'POST'])
def detail(request, pk):
    scope = request.scope
    row = get_object_or_404(rows(scope), pk=pk)
    if request.method == 'GET': return JsonResponse(serialize(row, scope, True))
    data = body(request)
    action = data.get('action')
    if action not in serialize(row, scope)['actions']:
        raise InvalidRequest('This action is unavailable for your role or the current work status.')
    version = forms.IntegerField(min_value=0).clean(data.get('version'))
    if version != row.version: raise InvalidRequest('This work changed. Reload before making another update.')
    notes = forms.CharField(max_length=4000, required=action in ('return', 'cancel', 'reassign', 'participants', 'reschedule')).clean(data.get('notes', ''))
    updates = {}
    if action == 'start': updates['status'] = 'In Progress'
    if action == 'submit':
        updates.update(meeting_data(data, row))
        updates['outcome'] = forms.CharField(max_length=4000).clean(data.get('outcome'))
        updates['occurred_at'] = forms.DateTimeField().clean(data.get('occurred_at'))
        if updates['occurred_at'] > timezone.now(): raise InvalidRequest('Actual work/visit time cannot be in the future.')
        if row.activity_id and updates['occurred_at'] != row.occurred_at:
            raise InvalidRequest('The recorded visit time is preserved. Add a new work item for another visit.')
        updates['next_action'] = forms.CharField(max_length=500, required=False).clean(data.get('next_action'))
        updates['next_date'] = forms.DateField(required=False).clean(data.get('next_date'))
        if updates['next_date'] and not updates['next_action']: raise InvalidRequest('Add the next action for the next date.')
        updates['status'] = 'Submitted'
    if action in ('approve', 'return', 'cancel'): updates['status'] = {'approve': 'Approved', 'return': 'Returned', 'cancel': 'Cancelled'}[action]
    if action == 'reassign':
        employee = forms.ModelChoiceField(queryset=scope.employees.filter(user__branch_id=row.branch_id, user__is_active=True)).clean(data.get('assigned_employee'))
        if employee.pk == row.assigned_employee_id: raise InvalidRequest('Choose a different employee.')
        updates.update(assigned_employee=employee, status='Assigned')
    if action == 'participants':
        employees = forms.ModelMultipleChoiceField(queryset=scope.employees.filter(user__branch_id=row.branch_id, user__is_active=True)).clean(data.get('assigned_employees'))
        if row.assigned_employee_id not in [e.pk for e in employees]: raise InvalidRequest('Include the lead employee or use Reassign work to change the lead.')
    if action == 'reschedule':
        from .calendar_api import end_time
        updates['due_at'] = forms.DateTimeField().clean(data.get('due_at'))
        proposed=data.get('calendar_end') if 'calendar_end' in data else row.calendar_end+(updates['due_at']-row.due_at) if row.calendar_end else None
        updates['calendar_end']=end_time(updates['due_at'],proposed)
    with transaction.atomic():
        if not WorkItem.objects.filter(pk=row.pk, version=version).update(**updates, version=F('version') + 1, updated_at=timezone.now()):
            raise InvalidRequest('This work changed. Reload and review the latest history.')
        row = rows(scope).get(pk=row.pk)
        if action == 'reassign': row.assigned_employees.set([row.assigned_employee_id])
        if action == 'participants': row.assigned_employees.set(employees)
        event(row, action, request.user, notes or row.outcome)
        if action == 'submit' and row.customer_id and not row.activity_id:
            activity = CustomerActivity.objects.create(customer=row.customer, inquiry=row.inquiry, is_initial=False,
                branch=row.branch, recorded_by=request.user, activity_type=row.work_type if row.work_type in ('Site visit', 'Measurement', 'Meeting') else 'Work submitted',
                notes=f'{row.title}\nPeople met: {people_text(row.met_contacts)}\nDiscussed: {row.discussed}\nOutcome: {row.outcome}\nLocation: {row.location}\nNext: {row.next_action} {row.next_date or ""}', occurred_at=row.occurred_at)
            WorkItem.objects.filter(pk=row.pk).update(activity=activity)
            row.activity = activity
        if row.project_id:
            ProjectActivity.objects.create(project=row.project, activity_type='Work ' + action, notes=f'{row.title}: {notes or row.outcome}', occurred_at=timezone.now(), recorded_by=request.user)
        from .sms_automation import notify_work, queue_visit
        if action in ('reassign', 'participants', 'reschedule'): notify_work(row, 'work_assigned', f'work:{row.pk}:assigned:{row.version}')
        if action == 'return': notify_work(row, 'work_returned', f'work:{row.pk}:returned:{row.version}')
        if action == 'approve': notify_work(row, 'work_approved', f'work:{row.pk}:approved:{row.version}')
        if action == 'submit' and row.activity_id: queue_visit(row.activity)
    return JsonResponse(serialize(row, scope, True))


@endpoint(['GET'])
def calendar(request):
    scope = request.scope
    try:
        start_date = parse_date(request.GET.get('from', ''))
        end_date = parse_date(request.GET.get('to', ''))
    except ValueError as error:
        raise InvalidRequest('Use dates in YYYY-MM-DD format.') from error
    if not start_date or not end_date:
        raise InvalidRequest('Choose a start and end date for the calendar.')
    if end_date < start_date:
        raise InvalidRequest('Calendar end date must be on or after the start date.')
    if (end_date - start_date).days > 92:
        raise InvalidRequest('Calendar ranges cannot exceed 93 days.')

    start_at = timezone.make_aware(datetime.combine(start_date, time.min), timezone.get_current_timezone())
    end_at = timezone.make_aware(datetime.combine(end_date + timedelta(days=1), time.min), timezone.get_current_timezone())
    work_items = filtered_branch(
        request,
        rows(scope).filter(due_at__gte=start_at, due_at__lt=end_at),
        'branch_id',
    )
    events = []
    for row in work_items:
        can_change_schedule = scope.has_permission('manage_work') and row.status not in ('Approved', 'Cancelled')
        events.append({
            'id': f'work-{row.pk}', 'record_type': 'work', 'record_id': row.pk,
            'title': row.title, 'work_type': row.work_type, 'start': row.due_at.isoformat(),
            'status': row.status, 'priority': row.priority, 'version': row.version,
            'customer': {'id': row.customer_id, 'name': row.customer.name, 'mobile': row.customer.mobile} if row.customer_id else None,
            'branch': {'id': row.branch_id, 'name': row.branch.name},
            'project': {'id': row.project_id, 'name': row.project.name} if row.project else None,
            'inquiry_id': row.inquiry_id, 'employee': str(row.assigned_employee),
            'location': row.location, 'notes': row.instructions,
            'can_reschedule': can_change_schedule, 'can_cancel': can_change_schedule,
        })

    follow_ups = FollowUp.objects.filter(
        inquiry__customer__organization=scope.organization,
        inquiry__branch__in=scope.branches,
        due_at__gte=start_at,
        due_at__lt=end_at,
    ).select_related(
        'inquiry__customer', 'inquiry__branch', 'inquiry__assigned_employee__user', 'assigned_employee__user',
        'created_by', 'completed_by', 'cancelled_by',
    ).prefetch_related('inquiry__assigned_employees__user')
    follow_ups = filtered_branch(request, follow_ups, 'inquiry__branch_id')
    from .follow_up_api import serialize as serialize_follow_up
    for row in follow_ups:
        item = serialize_follow_up(row, scope)
        events.append({
            'id': f'follow-up-{row.pk}', 'record_type': 'follow-up', 'record_id': row.pk,
            'title': row.action, 'work_type': 'Follow-up', 'start': row.due_at.isoformat(),
            'status': row.status, 'priority': row.priority, 'version': row.version,
            'customer': {'id': row.inquiry.customer_id, 'name': row.inquiry.customer.name,
                         'mobile': row.inquiry.customer.mobile},
            'branch': {'id': row.inquiry.branch_id, 'name': row.inquiry.branch.name},
            'project': None, 'inquiry_id': row.inquiry_id,
            'employee': item['assigned_employee']['name'] if item['assigned_employee'] else 'Unassigned',
            'location': '', 'notes': row.notes,
            'can_reschedule': item['can_reschedule'], 'can_cancel': item['can_cancel'],
        })
    events.sort(key=lambda item: (item['start'], item['record_type'], item['record_id']))
    return JsonResponse({'events': events})


@endpoint(['GET'])
def site_visits(request):
    scope = request.scope
    result = CustomerActivity.objects.filter(customer__organization=scope.organization, branch__in=scope.branches,
        activity_type__in=['Site visit', 'Measurement', 'Meeting']).select_related('customer', 'branch', 'recorded_by', 'work_item__project', 'work_item__assigned_employee__user').prefetch_related('work_item__assigned_employees__user', 'work_item__categories', 'work_item__attachments')
    if not scope.has_permission('manage_work'): result = result.filter(Q(recorded_by=request.user) | Q(work_item__assigned_employee__user=request.user) | Q(work_item__assigned_employees__user=request.user)).distinct()
    result = dates(request, filtered_branch(request, result, 'branch_id'), 'occurred_at__date')
    for key, field in [('customer', 'customer_id'), ('project', 'work_item__project_id'), ('employee', 'work_item__assigned_employee_id'), ('status', 'work_item__status')]:
        if request.GET.get(key) and request.GET[key] != 'all':
            value = integer(request.GET[key], key) if key != 'status' else request.GET[key]
            if key == 'employee':
                result = result.filter(Q(work_item__assigned_employee_id=value) | Q(work_item__assigned_employees__pk=value) | Q(work_item__isnull=True, recorded_by__employee__pk=value)).distinct()
            elif key == 'status' and value == 'Recorded activity': result = result.filter(work_item__isnull=True)
            else: result = result.filter(**{field: value})
    if request.GET.get('search'):
        q = request.GET['search']
        result = result.filter(Q(customer__name__icontains=q) | Q(customer__mobile__icontains=q) | Q(notes__icontains=q) | Q(work_item__location__icontains=q) | Q(work_item__met_contacts__icontains=q) | Q(work_item__discussed__icontains=q) | Q(work_item__outcome__icontains=q))
    def record(a):
        work = getattr(a, 'work_item', None)
        return {'id': a.pk, 'customer': {'id': a.customer_id, 'name': a.customer.name, 'mobile': a.customer.mobile},
                'branch': a.branch.name, 'type': a.activity_type, 'occurred_at': a.occurred_at.isoformat(),
                'recorded_by': name(a.recorded_by), 'notes': a.notes, 'work_id': work.pk if work else None,
                'project': work.project.name if work and work.project else '', 'employee': str(work.assigned_employee) if work else name(a.recorded_by),
                'employees': ', '.join(str(e) for e in work.assigned_employees.all()) if work else name(a.recorded_by),
                'categories': ', '.join(c.name for c in work.categories.all()) if work else '',
                'met_contacts': work.met_contacts if work else [], 'people_met': people_text(work.met_contacts) if work else '',
                'discussed': work.discussed if work else a.notes, 'latitude': str(work.latitude) if work and work.latitude is not None else '',
                'longitude': str(work.longitude) if work and work.longitude is not None else '',
                'attachments': [{'id': f.pk, 'name': f.original_name, 'caption': f.caption} for f in work.attachments.all()] if work else [],
                'location': work.location if work else '', 'status': work.status if work else 'Recorded activity',
                'outcome': work.outcome if work else a.notes, 'next_action': work.next_action if work else '', 'next_date': str(work.next_date or '') if work else ''}
    if request.GET.get('format'):
        keys = ['occurred_at', 'type', 'project', 'employees', 'categories', 'branch', 'people_met', 'discussed', 'location', 'latitude', 'longitude', 'status', 'outcome', 'next_action', 'next_date', 'recorded_by']
        return export_response(request, 'Site visit reports', ['Customer', 'Mobile', 'Actual date', 'Type', 'Project', 'Employees', 'Products / categories', 'Branch', 'People met / phone', 'Discussed', 'Location', 'Latitude', 'Longitude', 'Status', 'Outcome', 'Next action', 'Next date', 'Recorded by'],
            ([a.customer.name, a.customer.mobile] + [record(a)[key] for key in keys] for a in result))
    return paginate(request, result, record)


@endpoint(['POST'])
def attachment_upload(request, pk):
    from pathlib import Path
    row = get_object_or_404(rows(request.scope), pk=pk)
    if row.status in ('Approved', 'Cancelled'): raise InvalidRequest('Closed work cannot receive new attachments.')
    upload = request.FILES.get('file')
    if not upload or not 0 < upload.size <= 5 * 1024 * 1024: raise InvalidRequest('Choose an image or PDF up to 5 MB.')
    suffix = Path(upload.name).suffix.lower()
    header = upload.read(16); upload.seek(0)
    signatures = {'.pdf': header.startswith(b'%PDF-'), '.png': header.startswith(b'\x89PNG\r\n\x1a\n'),
                  '.jpg': header.startswith(b'\xff\xd8\xff'), '.jpeg': header.startswith(b'\xff\xd8\xff'),
                  '.webp': header.startswith(b'RIFF') and header[8:12] == b'WEBP'}
    if not signatures.get(suffix): raise InvalidRequest('Choose a valid PNG, JPEG, WebP image or PDF file.')
    digest = hashlib.sha256()
    for chunk in upload.chunks(): digest.update(chunk)
    upload.seek(0)
    previous = row.attachments.filter(sha256=digest.hexdigest()).first()
    if previous: return JsonResponse({'id': previous.pk, 'name': previous.original_name})
    caption = forms.CharField(max_length=500, required=False).clean(request.POST.get('caption', ''))
    record = WorkAttachment(work=row, file=upload, original_name=Path(upload.name).name[:200], caption=caption, sha256=digest.hexdigest(), uploaded_by=request.user)
    try:
        with transaction.atomic():
            if not WorkItem.objects.filter(pk=row.pk, version=row.version).exclude(status__in=['Approved', 'Cancelled']).update(version=F('version') + 1, updated_at=timezone.now()):
                raise InvalidRequest('Work changed while uploading. Reload before adding this attachment.')
            if row.attachments.count() >= 20: raise InvalidRequest('A work record can hold at most 20 attachments.')
            record.save()
            event(row, 'Attachment', request.user, record.original_name)
    except Exception:
        if record.file.name and record.file._committed: record.file.delete(save=False)
        raise
    return JsonResponse({'id': record.pk, 'name': record.original_name}, status=201)


@endpoint(['GET'])
def attachment_download(request, pk, attachment_id):
    from pathlib import Path
    row = get_object_or_404(rows(request.scope), pk=pk)
    attachment = get_object_or_404(WorkAttachment, pk=attachment_id, work=row)
    image_types = {'.jpg':'image/jpeg','.jpeg':'image/jpeg','.png':'image/png','.webp':'image/webp'}
    preview = request.GET.get('preview') == '1'
    suffix = Path(attachment.original_name).suffix.lower()
    preview_type = image_types.get(suffix) if preview else None
    if preview and suffix == '.pdf': preview_type = 'application/pdf'
    try: response = FileResponse(attachment.file.open('rb'), as_attachment=not bool(preview_type), filename=attachment.original_name, content_type=preview_type or 'application/octet-stream')
    except FileNotFoundError: raise InvalidRequest('This attachment is unavailable. Contact the administrator.')
    response['X-Content-Type-Options'] = 'nosniff'
    response['Content-Security-Policy'] = "default-src 'none'"
    return response
