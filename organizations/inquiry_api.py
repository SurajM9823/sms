"""Atomic customer/inquiry registration and organization-shared history."""
import hashlib
import json
from decimal import Decimal
from django import forms
from django.db import IntegrityError, transaction
from django.db.models import Q, F, Count, Sum, OuterRef, Subquery, DecimalField, IntegerField, Value
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .models import Customer, CustomerActivity, Inquiry, InquiryStageChange, Sale, ProductCategory
from .product_categories_api import selection_input, save_inquiry_selections
from .customer_api import CustomerForm, serialize as customer_data
from .workspace_api import endpoint, body, valid, paginate, filtered_branch, dates, InvalidRequest

ACTIVITY_TYPES = {
    'Showroom visit': 'Showroom visit', 'Phone inquiry': 'Phone call',
    'Website / Social media': 'Online inquiry', 'Employee reference': 'Reference recorded',
    'Employee site visit': 'Site visit', 'Other': 'Other interaction',
}


class RegistrationForm(forms.ModelForm):
    request_id = forms.UUIDField()
    occurred_at = forms.DateTimeField()
    estimated_value = forms.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0'), required=False)

    class Meta:
        model = Inquiry
        fields = ['branch', 'assigned_employee', 'assigned_employees', 'categories', 'source', 'interested_in', 'requirements', 'estimated_value', 'next_follow_up']

    def __init__(self, *args, scope, **kwargs):
        if args: args = (selection_input(args[0], 'assigned_employees', 'assigned_employee'), *args[1:])
        super().__init__(*args, **kwargs)
        self.fields['branch'].queryset = scope.branches.filter(status='Active')
        self.fields['assigned_employee'].queryset = scope.employees.filter(user__is_active=True, user__branch__status='Active')
        self.fields['assigned_employees'].queryset = self.fields['assigned_employee'].queryset
        self.fields['categories'].queryset = ProductCategory.objects.filter(organization=scope.organization, active=True)

    def clean(self):
        data = super().clean()
        employee, branch = data.get('assigned_employee'), data.get('branch')
        if employee and branch and employee.user.branch_id != branch.pk:
            self.add_error('assigned_employee', 'Choose an active employee in the inquiry branch.')
        employees = list(data.get('assigned_employees', []))
        if branch and any(employee.user.branch_id != branch.pk for employee in employees):
            self.add_error('assigned_employees', 'Choose active employees in the inquiry branch.')
        data['assigned_employee'] = employees[0] if employees else None
        if 'categories' in self.data:
            data['interested_in'] = ', '.join(category.name for category in data.get('categories', []))[:200]
        occurred = data.get('occurred_at')
        if occurred and occurred > timezone.now():
            self.add_error('occurred_at', 'The interaction cannot be in the future.')
        follow_up = data.get('next_follow_up')
        if follow_up and follow_up < timezone.localdate():
            self.add_error('next_follow_up', 'Choose today or a future follow-up date.')
        return data


def inquiry_data(row, scope=None):
    from .follow_up_api import can_work
    employee = row.assigned_employee
    projects = [{'id': project.pk, 'name': project.name, 'status': project.status} for project in row.projects.all()]
    return {'id': row.pk, 'customer_id': row.customer_id, 'customer_name': row.customer.name, 'customer_mobile': row.customer.mobile,
            'customer_site_address': row.customer.delivery_address or row.customer.address,
            'branch': {'id': row.branch_id, 'name': row.branch.name},
            'registered_by': row.registered_by.get_full_name() or row.registered_by.username if row.registered_by else 'Former user',
            'assigned_employee': {'id': employee.pk, 'name': employee.user.get_full_name() or employee.user.username} if employee else None,
            'assigned_employees': [{'id': e.pk, 'name': str(e)} for e in row.assigned_employees.all()] or ([{'id': employee.pk, 'name': str(employee)}] if employee else []),
            'categories': [{'id': category.pk, 'name': category.name} for category in row.categories.all()],
            'source': row.source, 'interested_in': row.interested_in, 'requirements': row.requirements,
            'estimated_value': str(row.estimated_value) if row.estimated_value is not None else None,
            'next_follow_up': row.next_follow_up.isoformat() if row.next_follow_up else None,
            'status': row.status, 'created_at': row.created_at.isoformat(), 'version': row.version,
            'loss_reason': row.loss_reason, 'pending_follow_up_count': row.pending_follow_up_count,
            'sales_count': row.sales_count, 'sales_total': format(row.sales_total, '.2f'),
            'projects': projects,
            'can_convert_project': bool(scope and can_work(scope, row) and row.status != 'Lost' and
                                        row.customer.status == 'Active' and row.branch.status == 'Active' and not projects),
            'can_record_sale': bool(scope and row.customer.status == 'Active' and scope.can_record_sale),
            'can_update_stage': bool(scope and can_work(scope, row) and row.branch.status == 'Active' and row.status != 'Won'),
            'can_schedule': bool(scope and can_work(scope, row) and row.status != 'Lost' and row.customer.status == 'Active' and row.branch.status == 'Active')}


def inquiries_for(scope):
    if not hasattr(scope, 'can_record_sale'):
        scope.can_record_sale = scope.branches.filter(status='Active').exists()
    totals = Sale.objects.filter(inquiry_id=OuterRef('pk'), is_voided=False).values('inquiry_id').annotate(total=Sum('amount'), count=Count('pk'))
    return Inquiry.objects.filter(customer__organization=scope.organization).select_related('customer', 'branch', 'registered_by', 'assigned_employee__user').prefetch_related('assigned_employees__user', 'categories', 'projects').annotate(
        pending_follow_up_count=Count('follow_ups', filter=Q(follow_ups__status='Pending'), distinct=True),
        sales_total=Coalesce(Subquery(totals.values('total')[:1]), Value(Decimal('0.00')), output_field=DecimalField(max_digits=14, decimal_places=2)),
        sales_count=Coalesce(Subquery(totals.values('count')[:1]), Value(0), output_field=IntegerField())).order_by('-created_at', '-pk')


def result(row, scope, status=200):
    return JsonResponse({'inquiry': inquiry_data(row, scope), 'customer': customer_data(row.customer, scope)}, status=status)


@endpoint(['GET', 'POST'])
def inquiries(request):
    scope = request.scope
    if request.method == 'GET':
        rows = dates(request, filtered_branch(request, inquiries_for(scope), 'branch_id'), 'created_at__date')
        status = request.GET.get('status', 'all')
        if status != 'all':
            if status not in dict(Inquiry.STAGES):
                raise InvalidRequest('Invalid inquiry stage.')
            rows = rows.filter(status=status)
        customer = request.GET.get('customer')
        if customer:
            customer = get_object_or_404(Customer, pk=positive_id(customer), organization=scope.organization)
            rows = rows.filter(customer=customer)
        search = request.GET.get('search', '').strip()
        if search:
            rows = rows.filter(Q(customer__name__icontains=search) | Q(customer__mobile__icontains=search) | Q(requirements__icontains=search) | Q(interested_in__icontains=search) | Q(categories__name__icontains=search)).distinct()
        if request.GET.get('employee'):
            employee_id = positive_id(request.GET['employee'])
            rows = rows.filter(Q(assigned_employees__pk=employee_id) | Q(assigned_employee_id=employee_id)).distinct()
        if request.GET.get('category'): rows = rows.filter(categories__pk=positive_id(request.GET['category'])).distinct()
        if request.GET.get('source'): rows = rows.filter(source=request.GET['source'])
        return paginate(request, rows, lambda row: inquiry_data(row, scope))
    data = body(request)
    # Normalize JSON ordering for retry detection; IDs and payload must match.
    fingerprint = hashlib.sha256(json.dumps({k: v for k, v in data.items() if k != 'request_id'}, sort_keys=True).encode()).hexdigest()
    branch_field = forms.ModelChoiceField(queryset=scope.branches.filter(status='Active'))
    request_field = forms.UUIDField()
    branch = branch_field.clean(data.get('branch'))
    request_id = request_field.clean(data.get('request_id'))
    previous = inquiries_for(scope).filter(branch=branch, request_id=request_id).first()
    if previous:
        if previous.request_fingerprint != fingerprint or previous.registered_by_id != request.user.pk:
            raise InvalidRequest('This registration reference has already been used. Start a new inquiry.')
        return result(previous, scope)
    form = valid(RegistrationForm(data, scope=scope))
    customer_id = data.get('customer_id')
    new_data = data.get('new_customer')
    if bool(customer_id) == bool(new_data):
        raise InvalidRequest('Select an existing customer or provide new customer details, but not both.')
    customer_form = None
    if customer_id:
        customer = get_object_or_404(Customer, pk=positive_id(customer_id), organization=scope.organization)
        if customer.status != 'Active':
            raise InvalidRequest('This customer is inactive. Ask the responsible branch to activate their profile first.')
        if not customer.name.strip() or not customer.mobile:
            raise InvalidRequest('Customer name and mobile are required. Update the customer profile first.')
    else:
        if not isinstance(new_data, dict):
            raise InvalidRequest('Provide new customer details as an object.')
        # A caller cannot override organization/branch/status via nested data.
        new_data = {**new_data, 'branch': branch.pk, 'status': 'Active'}
        new_data.setdefault('customer_type', 'Homeowner')
        customer_form = valid(CustomerForm(new_data, scope=scope))
    try:
        with transaction.atomic():
            if customer_form:
                customer = customer_form.save()
            inquiry = form.save(commit=False)
            inquiry.customer = customer
            inquiry.registered_by = request.user
            inquiry.request_id = request_id
            inquiry.request_fingerprint = fingerprint
            inquiry.save()
            save_inquiry_selections(form, inquiry)
            CustomerActivity.objects.create(customer=customer, inquiry=inquiry, branch=branch, recorded_by=request.user,
                                            activity_type=ACTIVITY_TYPES[inquiry.source], notes=inquiry.requirements,
                                            occurred_at=form.cleaned_data['occurred_at'])
    except IntegrityError:
        previous = inquiries_for(scope).filter(branch=branch, request_id=request_id).first()
        if previous and previous.request_fingerprint == fingerprint and previous.registered_by_id == request.user.pk:
            return result(previous, scope)
        raise InvalidRequest('The customer or inquiry was saved by another request. Search the mobile number and reuse the existing customer.')
    return result(inquiries_for(scope).get(pk=inquiry.pk), scope, 201)


def positive_id(value):
    from .workspace_api import integer
    return integer(value, 'customer')


MANUAL_INTERACTIONS = ['Phone call', 'Showroom visit', 'Site visit', 'Meeting', 'Online message', 'Other interaction']


class InteractionForm(forms.ModelForm):
    activity_type = forms.ChoiceField(choices=[(value, value) for value in MANUAL_INTERACTIONS])
    request_id = forms.UUIDField()

    class Meta:
        model = CustomerActivity
        fields = ['branch', 'inquiry', 'activity_type', 'notes', 'occurred_at']

    def __init__(self, *args, scope, customer, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['branch'].queryset = scope.branches.filter(status='Active')
        self.fields['inquiry'].queryset = Inquiry.objects.filter(customer=customer)
        self.instance.customer = customer
        self.instance.is_initial = False

    def clean_occurred_at(self):
        value = self.cleaned_data['occurred_at']
        if value > timezone.now():
            raise forms.ValidationError('Record when the interaction happened; future interactions belong in Follow-ups.')
        return value


def activity_data(row):
    work = getattr(row, 'work_item', None)
    return {'id': row.pk, 'work_id': work.pk if work else None, 'inquiry_id': row.inquiry_id, 'activity_type': row.activity_type, 'notes': row.notes,
            'branch': {'id': row.branch_id, 'name': row.branch.name}, 'occurred_at': row.occurred_at.isoformat(),
            'created_at': row.created_at.isoformat(), 'is_initial': row.is_initial,
            'recorded_by': row.recorded_by.get_full_name() or row.recorded_by.username if row.recorded_by else 'Former user'}


@endpoint(['GET', 'POST'])
def activities(request, pk):
    customer = get_object_or_404(Customer, pk=pk, organization=request.scope.organization)
    if request.method == 'POST':
        data = body(request)
        request_id = forms.UUIDField().clean(data.get('request_id'))
        digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        previous = customer.activities.select_related('branch', 'recorded_by').filter(request_id=request_id).first()
        if previous:
            if previous.request_fingerprint != digest or previous.recorded_by_id != request.user.pk:
                raise InvalidRequest('This interaction reference has already been used with different details.')
            return JsonResponse(activity_data(previous))
        if customer.status != 'Active':
            raise InvalidRequest('Activate the customer before recording a new interaction.')
        form = valid(InteractionForm(data, scope=request.scope, customer=customer))
        try:
            with transaction.atomic():
                row = form.save(commit=False)
                row.recorded_by = request.user
                row.request_id = request_id
                row.request_fingerprint = digest
                row.save()
        except IntegrityError:
            previous = customer.activities.select_related('branch', 'recorded_by').filter(request_id=request_id).first()
            if previous and previous.request_fingerprint == digest and previous.recorded_by_id == request.user.pk:
                return JsonResponse(activity_data(previous))
            raise InvalidRequest('This interaction conflicts with a saved request. Refresh history and check before retrying.')
        return JsonResponse(activity_data(row), status=201)
    rows = customer.activities.select_related('branch', 'recorded_by', 'work_item')
    rows = dates(request, filtered_branch(request, rows, 'branch_id'), 'occurred_at__date')
    if request.GET.get('type') and request.GET['type'] != 'all':
        rows = rows.filter(activity_type=request.GET['type'])
    if request.GET.get('search', '').strip():
        rows = rows.filter(notes__icontains=request.GET['search'].strip())
    if request.GET.get('inquiry'):
        rows = rows.filter(inquiry_id=positive_id(request.GET['inquiry']))
    return paginate(request, rows, activity_data)


class StageForm(forms.Form):
    status = forms.ChoiceField(choices=[stage for stage in Inquiry.STAGES if stage[0] != 'Won'])
    version = forms.IntegerField(min_value=0)
    request_id = forms.UUIDField()
    reason = forms.CharField(max_length=2000)
    loss_reason = forms.ChoiceField(choices=[('', '')] + Inquiry.LOSS_REASONS, required=False)

    def clean(self):
        data = super().clean()
        if data.get('status') == 'Lost' and not data.get('loss_reason'):
            self.add_error('loss_reason', 'Choose why this inquiry was lost.')
        if data.get('status') != 'Lost' and data.get('loss_reason'):
            self.add_error('loss_reason', 'Loss reasons apply only when marking an inquiry Lost.')
        return data


@endpoint(['POST'])
def update_stage(request, pk):
    from .follow_up_api import require_work
    row = get_object_or_404(inquiries_for(request.scope), pk=pk)
    require_work(request.scope, row)
    data = body(request)
    request_id = forms.UUIDField().clean(data.get('request_id'))
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    previous = row.stage_changes.filter(request_id=request_id).first()
    if previous:
        if previous.request_fingerprint != digest or previous.changed_by_id != request.user.pk:
            raise InvalidRequest('This stage-change reference was already used with different details.')
        return JsonResponse(inquiry_data(row, request.scope))
    form = valid(StageForm(data))
    values = form.cleaned_data
    if row.status == 'Won':
        raise InvalidRequest('This inquiry is Won through a recorded sale. Its stage cannot be changed manually.')
    if row.version != values['version']:
        raise InvalidRequest('This inquiry changed since you opened it. Refresh inquiries and try again.')
    if row.status == values['status']:
        raise InvalidRequest('Choose a different inquiry stage.')
    if row.customer.status != 'Active' and values['status'] not in ['Lost', 'On Hold']:
        raise InvalidRequest('Activate the customer before progressing or reopening this inquiry.')
    try:
        with transaction.atomic():
            updated = Inquiry.objects.filter(pk=row.pk, version=row.version).update(status=values['status'],
                loss_reason=values.get('loss_reason', ''), version=F('version') + 1)
            if not updated:
                raise InvalidRequest('This inquiry changed since you opened it. Refresh inquiries and try again.')
            InquiryStageChange.objects.create(inquiry=row, from_stage=row.status, to_stage=values['status'], reason=values['reason'],
                loss_reason=values.get('loss_reason', ''), changed_by=request.user, request_id=request_id, request_fingerprint=digest)
            CustomerActivity.objects.create(customer=row.customer, inquiry=row, branch=row.branch, recorded_by=request.user,
                is_initial=False, activity_type='Inquiry stage changed', occurred_at=timezone.now(),
                notes=f"{row.status} → {values['status']}\n{values.get('loss_reason', '')}\n{values['reason']}")
    except IntegrityError:
        previous = row.stage_changes.filter(request_id=request_id).first()
        if not previous or previous.request_fingerprint != digest or previous.changed_by_id != request.user.pk:
            raise InvalidRequest('This change conflicts with a saved request. Refresh inquiries and retry.')
    return JsonResponse(inquiry_data(inquiries_for(request.scope).get(pk=pk), request.scope))


@endpoint(['GET'])
def stage_history(request, pk):
    row = get_object_or_404(inquiries_for(request.scope), pk=pk)
    return paginate(request, row.stage_changes.select_related('changed_by'), lambda item: {
        'id': item.pk, 'from_stage': item.from_stage, 'to_stage': item.to_stage, 'reason': item.reason,
        'loss_reason': item.loss_reason, 'changed_at': item.changed_at.isoformat(),
        'changed_by': item.changed_by.get_full_name() or item.changed_by.username if item.changed_by else 'Former user',
    })
