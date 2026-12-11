"""Branch-scoped work execution, issue reassignment, review and visit reporting."""
import hashlib
import json
from django import forms
from django.db import transaction
from django.db.models import F, Q
from django.http import JsonResponse, FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .models import WorkItem, WorkEvent, WorkAttachment, Customer, Inquiry, Project, CustomerActivity, ProjectActivity
from .workspace_api import endpoint, body, valid, paginate, integer, filtered_branch, dates, InvalidRequest
from .workspace_exports import export_response


def name(user):
    return user.get_full_name() or user.username if user else 'Former user'


def rows(scope):
    result = WorkItem.objects.filter(organization=scope.organization, branch__in=scope.branches).select_related(
        'customer', 'branch', 'project', 'assigned_employee__user', 'created_by')
    if not scope.manage_employees:
        result = result.filter(assigned_employee__user=scope.user)
    return result


def serialize(row, scope, detail=False):
    manager = scope.manage_employees
    own = row.assigned_employee.user_id == scope.user.pk
    actions = []
    if row.status in ('Assigned', 'Returned') and (own or manager): actions.append('start')
    if row.status in ('Assigned', 'In Progress', 'Returned') and (own or manager): actions.append('submit')
    if row.status == 'Submitted' and manager:
        actions.append('return')
        submitter = row.events.filter(action='submit').order_by('-pk').values_list('actor_id', flat=True).first()
        if not own and submitter != scope.user.pk: actions.append('approve')
    if row.status not in ('Approved', 'Cancelled') and manager:
        actions.extend(['reassign', 'reschedule', 'cancel'])
    data = {'id': row.pk, 'title': row.title, 'work_type': row.work_type, 'priority': row.priority,
            'branch': {'id': row.branch_id, 'name': row.branch.name},
            'customer': {'id': row.customer_id, 'name': row.customer.name, 'mobile': row.customer.mobile},
            'inquiry_id': row.inquiry_id, 'project': {'id': row.project_id, 'name': row.project.name} if row.project else None,
            'assigned_employee': {'id': row.assigned_employee_id, 'name': str(row.assigned_employee)},
            'created_by': name(row.created_by), 'due_at': row.due_at.isoformat(), 'location': row.location,
            'instructions': row.instructions, 'status': row.status, 'outcome': row.outcome,
            'next_action': row.next_action, 'next_date': row.next_date.isoformat() if row.next_date else None,
            'occurred_at': row.occurred_at.isoformat() if row.occurred_at else None, 'version': row.version,
            'overdue': row.due_at < timezone.now() and row.status not in ('Submitted', 'Approved', 'Cancelled'),
            'actions': actions, 'created_at': row.created_at.isoformat()}
    if detail:
        data['attachments'] = [{'id': a.pk, 'name': a.original_name, 'created_at': a.created_at.isoformat()} for a in row.attachments.all()]
        data['history'] = [{'id': e.pk, 'action': e.action, 'notes': e.notes, 'actor': name(e.actor),
                            'snapshot': e.snapshot, 'created_at': e.created_at.isoformat()} for e in row.events.select_related('actor')]
    return data


class WorkForm(forms.ModelForm):
    request_id = forms.UUIDField()

    class Meta:
        model = WorkItem
        fields = ['branch', 'customer', 'inquiry', 'project', 'title', 'work_type', 'priority',
                  'assigned_employee', 'due_at', 'location', 'instructions', 'request_id']

    def __init__(self, *args, scope, **kwargs):
        super().__init__(*args, **kwargs)
        self.scope = scope
        self.fields['branch'].queryset = scope.branches.filter(status='Active')
        self.fields['customer'].queryset = Customer.objects.filter(organization=scope.organization, status='Active')
        self.fields['inquiry'].queryset = Inquiry.objects.filter(customer__organization=scope.organization, branch__in=scope.branches)
        self.fields['project'].queryset = Project.objects.filter(organization=scope.organization, branch__in=scope.branches)
        self.fields['assigned_employee'].queryset = scope.employees.filter(user__is_active=True, user__branch__status='Active')

    def clean(self):
        data = super().clean()
        customer, project, inquiry, branch, employee = [data.get(k) for k in ['customer', 'project', 'inquiry', 'branch', 'assigned_employee']]
        if project and customer and project.customer_id != customer.pk: self.add_error('project', 'Project must belong to the selected customer.')
        if project and branch and project.branch_id != branch.pk: self.add_error('project', 'Project must belong to the selected branch.')
        if inquiry and customer and inquiry.customer_id != customer.pk: self.add_error('inquiry', 'Inquiry must belong to the selected customer.')
        if inquiry and branch and inquiry.branch_id != branch.pk: self.add_error('inquiry', 'Inquiry must belong to the selected branch.')
        if data.get('work_type') == 'Project issue' and not project: self.add_error('project', 'Select the project with the issue.')
        if employee and branch and employee.user.branch_id != branch.pk: self.add_error('assigned_employee', 'Choose an active employee in this branch.')
        if employee and not self.scope.manage_employees and employee.user_id != self.scope.user.pk:
            self.add_error('assigned_employee', 'You can register work only for yourself.')
        return data


def event(row, action, user, notes):
    WorkEvent.objects.create(work=row, action=action, actor=user, notes=notes,
        snapshot={'status': row.status, 'employee_id': row.assigned_employee_id, 'employee': str(row.assigned_employee),
                  'due_at': row.due_at.isoformat(), 'outcome': row.outcome, 'next_action': row.next_action,
                  'next_date': str(row.next_date or ''), 'occurred_at': row.occurred_at.isoformat() if row.occurred_at else None})


def filtered(request):
    result = dates(request, filtered_branch(request, rows(request.scope), 'branch_id'), 'due_at__date')
    for key, field in [('status', 'status'), ('work_type', 'work_type'), ('priority', 'priority'),
                       ('customer', 'customer_id'), ('project', 'project_id'), ('employee', 'assigned_employee_id')]:
        value = request.GET.get(key)
        if value and value != 'all':
            if key in ('customer', 'project', 'employee'): value = integer(value, key)
            result = result.filter(**{field: value})
    if request.GET.get('overdue') == 'true': result = result.filter(due_at__lt=timezone.now()).exclude(status__in=['Submitted', 'Approved', 'Cancelled'])
    if request.GET.get('search'):
        q = request.GET['search'].strip()
        result = result.filter(Q(title__icontains=q) | Q(customer__name__icontains=q) | Q(customer__mobile__icontains=q) | Q(location__icontains=q) | Q(project__name__icontains=q))
    return result


@endpoint(['GET', 'POST'])
def work(request):
    scope = request.scope
    if request.method == 'GET':
        result = filtered(request)
        if request.GET.get('format'):
            return export_response(request, 'Work and project issues',
                ['Title', 'Type', 'Status', 'Priority', 'Customer', 'Mobile', 'Project', 'Employee', 'Branch', 'Due', 'Actual visit', 'Location', 'Outcome', 'Next action', 'Next date'],
                ((r.title, r.work_type, r.status, r.priority, r.customer.name, r.customer.mobile, r.project.name if r.project else '', str(r.assigned_employee), r.branch.name, r.due_at, r.occurred_at, r.location, r.outcome, r.next_action, r.next_date) for r in result))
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
        event(row, 'Assigned', request.user, row.instructions)
        from .sms_automation import work_notice
        work_notice(row, 'work_assigned', f'work:{row.pk}:assigned:0')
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
    notes = forms.CharField(max_length=4000, required=action in ('return', 'cancel', 'reassign', 'reschedule')).clean(data.get('notes', ''))
    updates = {}
    if action == 'start': updates['status'] = 'In Progress'
    if action == 'submit':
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
    if action == 'reschedule': updates['due_at'] = forms.DateTimeField().clean(data.get('due_at'))
    with transaction.atomic():
        if not WorkItem.objects.filter(pk=row.pk, version=version).update(**updates, version=F('version') + 1, updated_at=timezone.now()):
            raise InvalidRequest('This work changed. Reload and review the latest history.')
        row = rows(scope).get(pk=row.pk)
        event(row, action, request.user, notes or row.outcome)
        if action == 'submit' and not row.activity_id:
            activity = CustomerActivity.objects.create(customer=row.customer, inquiry=row.inquiry, is_initial=False,
                branch=row.branch, recorded_by=request.user, activity_type=row.work_type if row.work_type in ('Site visit', 'Measurement', 'Meeting') else 'Work submitted',
                notes=f'{row.title}\n{row.outcome}\nLocation: {row.location}\nNext: {row.next_action} {row.next_date or ""}', occurred_at=row.occurred_at)
            WorkItem.objects.filter(pk=row.pk).update(activity=activity)
            row.activity = activity
        if row.project_id:
            ProjectActivity.objects.create(project=row.project, activity_type='Work ' + action, notes=f'{row.title}: {notes or row.outcome}', occurred_at=timezone.now(), recorded_by=request.user)
        from .sms_automation import work_notice, queue_visit
        if action in ('reassign', 'reschedule'): work_notice(row, 'work_assigned', f'work:{row.pk}:assigned:{row.version}')
        if action == 'return': work_notice(row, 'work_returned', f'work:{row.pk}:returned:{row.version}')
        if action == 'approve': work_notice(row, 'work_approved', f'work:{row.pk}:approved:{row.version}')
        if action == 'submit' and row.activity_id: queue_visit(row.activity)
    return JsonResponse(serialize(row, scope, True))


@endpoint(['GET'])
def site_visits(request):
    scope = request.scope
    result = CustomerActivity.objects.filter(customer__organization=scope.organization, branch__in=scope.branches,
        activity_type__in=['Site visit', 'Measurement']).select_related('customer', 'branch', 'recorded_by', 'work_item__project', 'work_item__assigned_employee__user')
    if not scope.manage_employees: result = result.filter(Q(recorded_by=request.user) | Q(work_item__assigned_employee__user=request.user))
    result = dates(request, filtered_branch(request, result, 'branch_id'), 'occurred_at__date')
    for key, field in [('customer', 'customer_id'), ('project', 'work_item__project_id'), ('employee', 'work_item__assigned_employee_id'), ('status', 'work_item__status')]:
        if request.GET.get(key) and request.GET[key] != 'all':
            value = integer(request.GET[key], key) if key != 'status' else request.GET[key]
            if key == 'employee':
                result = result.filter(Q(work_item__assigned_employee_id=value) | Q(work_item__isnull=True, recorded_by__employee__pk=value))
            elif key == 'status' and value == 'Recorded activity': result = result.filter(work_item__isnull=True)
            else: result = result.filter(**{field: value})
    if request.GET.get('search'):
        q = request.GET['search']
        result = result.filter(Q(customer__name__icontains=q) | Q(customer__mobile__icontains=q) | Q(notes__icontains=q) | Q(work_item__location__icontains=q))
    def record(a):
        work = getattr(a, 'work_item', None)
        return {'id': a.pk, 'customer': {'id': a.customer_id, 'name': a.customer.name, 'mobile': a.customer.mobile},
                'branch': a.branch.name, 'type': a.activity_type, 'occurred_at': a.occurred_at.isoformat(),
                'recorded_by': name(a.recorded_by), 'notes': a.notes, 'work_id': work.pk if work else None,
                'project': work.project.name if work and work.project else '', 'employee': str(work.assigned_employee) if work else name(a.recorded_by),
                'location': work.location if work else '', 'status': work.status if work else 'Recorded activity',
                'outcome': work.outcome if work else a.notes, 'next_action': work.next_action if work else '', 'next_date': str(work.next_date or '') if work else ''}
    if request.GET.get('format'):
        keys = ['occurred_at', 'type', 'project', 'employee', 'branch', 'location', 'status', 'outcome', 'next_action', 'next_date', 'recorded_by']
        return export_response(request, 'Site visit reports', ['Customer', 'Mobile', 'Actual date', 'Type', 'Project', 'Employee', 'Branch', 'Location', 'Status', 'Outcome', 'Next action', 'Next date', 'Recorded by'],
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
    record = WorkAttachment(work=row, file=upload, original_name=Path(upload.name).name[:200], uploaded_by=request.user)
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
    row = get_object_or_404(rows(request.scope), pk=pk)
    attachment = get_object_or_404(WorkAttachment, pk=attachment_id, work=row)
    try: response = FileResponse(attachment.file.open('rb'), as_attachment=True, filename=attachment.original_name, content_type='application/octet-stream')
    except FileNotFoundError: raise InvalidRequest('This attachment is unavailable. Contact the administrator.')
    response['X-Content-Type-Options'] = 'nosniff'
    return response
