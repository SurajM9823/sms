"""Atomic customer/inquiry registration and organization-shared history."""
import hashlib
import json
from decimal import Decimal
from django import forms
from django.db import IntegrityError, transaction
from django.db.models import Q, F, Count
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .models import Customer, CustomerActivity, Inquiry, InquiryStageChange
from .customer_api import CustomerForm, serialize as customer_data
from .workspace_api import endpoint, body, valid, paginate, filtered_branch, InvalidRequest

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
        fields = ['branch', 'assigned_employee', 'source', 'interested_in', 'requirements', 'estimated_value', 'next_follow_up']

    def __init__(self, *args, scope, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['branch'].queryset = scope.branches.filter(status='Active')
        self.fields['assigned_employee'].queryset = scope.employees.filter(user__is_active=True, user__branch__status='Active')

    def clean(self):
        data = super().clean()
        employee, branch = data.get('assigned_employee'), data.get('branch')
        if employee and branch and employee.user.branch_id != branch.pk:
            self.add_error('assigned_employee', 'Choose an active employee in the inquiry branch.')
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
    return {'id': row.pk, 'customer_id': row.customer_id, 'customer_name': row.customer.name, 'customer_mobile': row.customer.mobile,
            'branch': {'id': row.branch_id, 'name': row.branch.name},
            'registered_by': row.registered_by.get_full_name() or row.registered_by.username if row.registered_by else 'Former user',
            'assigned_employee': {'id': employee.pk, 'name': employee.user.get_full_name() or employee.user.username} if employee else None,
            'source': row.source, 'interested_in': row.interested_in, 'requirements': row.requirements,
            'estimated_value': str(row.estimated_value) if row.estimated_value is not None else None,
            'next_follow_up': row.next_follow_up.isoformat() if row.next_follow_up else None,
            'status': row.status, 'created_at': row.created_at.isoformat(), 'version': row.version,
            'loss_reason': row.loss_reason, 'pending_follow_up_count': row.pending_follow_up_count,
            'can_update_stage': bool(scope and can_work(scope, row) and row.branch.status == 'Active'),
            'can_schedule': bool(scope and can_work(scope, row) and row.status != 'Lost' and row.customer.status == 'Active' and row.branch.status == 'Active')}


def inquiries_for(scope):
    return Inquiry.objects.filter(customer__organization=scope.organization).select_related('customer', 'branch', 'registered_by', 'assigned_employee__user').annotate(
        pending_follow_up_count=Count('follow_ups', filter=Q(follow_ups__status='Pending'))).order_by('-created_at', '-pk')


def result(row, scope, status=200):
    return JsonResponse({'inquiry': inquiry_data(row, scope), 'customer': customer_data(row.customer, scope)}, status=status)


@endpoint(['GET', 'POST'])
def inquiries(request):
    scope = request.scope
    if request.method == 'GET':
        rows = filtered_branch(request, inquiries_for(scope), 'branch_id')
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
            rows = rows.filter(Q(customer__name__icontains=search) | Q(customer__mobile__icontains=search) | Q(requirements__icontains=search) | Q(interested_in__icontains=search))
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


@endpoint(['GET'])
def activities(request, pk):
    customer = get_object_or_404(Customer, pk=pk, organization=request.scope.organization)
    rows = customer.activities.select_related('branch', 'recorded_by')
    return paginate(request, rows, lambda row: {
        'id': row.pk, 'inquiry_id': row.inquiry_id, 'activity_type': row.activity_type, 'notes': row.notes,
        'branch': {'id': row.branch_id, 'name': row.branch.name}, 'occurred_at': row.occurred_at.isoformat(),
        'recorded_by': row.recorded_by.get_full_name() or row.recorded_by.username if row.recorded_by else 'Former user',
    })


class StageForm(forms.Form):
    status = forms.ChoiceField(choices=Inquiry.STAGES)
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
