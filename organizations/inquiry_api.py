"""Atomic customer/inquiry registration and organization-shared history."""
import hashlib
import json
from decimal import Decimal
from django import forms
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .models import Customer, CustomerActivity, Inquiry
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
            'status': row.status, 'created_at': row.created_at.isoformat(),
            'can_schedule': can_work(scope, row) if scope else False}


def inquiries_for(scope):
    return Inquiry.objects.filter(customer__organization=scope.organization).select_related('customer', 'branch', 'registered_by', 'assigned_employee__user')


def result(row, scope, status=200):
    return JsonResponse({'inquiry': inquiry_data(row, scope), 'customer': customer_data(row.customer, scope)}, status=status)


@endpoint(['GET', 'POST'])
def inquiries(request):
    scope = request.scope
    if request.method == 'GET':
        rows = filtered_branch(request, inquiries_for(scope), 'branch_id')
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
