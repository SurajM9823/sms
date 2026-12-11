"""Persistent sales summaries and sale-backed inquiry conversion."""
import hashlib
import json
import uuid
from decimal import Decimal
from django import forms
from django.db import IntegrityError, transaction
from django.db.models import Q, F
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .models import Sale, Customer, Inquiry, CustomerActivity, InquiryStageChange, Project, ProductCategory
from .product_categories_api import selection_input
from .workspace_api import endpoint, body, valid, paginate, integer, dates, filtered_branch, InvalidRequest


class SaleForm(forms.ModelForm):
    request_id = forms.UUIDField()
    amount = forms.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0.01'))

    class Meta:
        model = Sale
        fields = ['customer', 'inquiry', 'project', 'branch', 'employee', 'employees', 'categories', 'date', 'reference', 'amount', 'notes']

    def __init__(self, *args, scope, **kwargs):
        if args: args = (selection_input(args[0], 'employees', 'employee'), *args[1:])
        super().__init__(*args, **kwargs)
        self.fields['customer'].queryset = Customer.objects.filter(organization=scope.organization, status='Active')
        self.fields['inquiry'].queryset = Inquiry.objects.filter(customer__organization=scope.organization)
        self.fields['project'].queryset = Project.objects.filter(organization=scope.organization)
        self.fields['branch'].queryset = scope.branches.filter(status='Active')
        self.fields['employee'].queryset = scope.employees.filter(user__is_active=True, user__branch__status='Active')
        self.fields['employees'].queryset = self.fields['employee'].queryset
        self.fields['categories'].queryset = ProductCategory.objects.filter(organization=scope.organization, active=True)
        self.instance.organization = scope.organization

    def clean_date(self):
        value = self.cleaned_data['date']
        if value > timezone.localdate():
            raise forms.ValidationError('Sale date cannot be in the future.')
        return value

    def clean(self):
        values = super().clean()
        customer, inquiry, project, branch, employee = [values.get(key) for key in ['customer', 'inquiry', 'project', 'branch', 'employee']]
        if inquiry and customer and inquiry.customer_id != customer.pk:
            self.add_error('inquiry', 'Choose an inquiry belonging to this customer.')
        if project and customer and project.customer_id != customer.pk:
            self.add_error('project', 'Choose a project belonging to this customer.')
        if employee and branch and employee.user.branch_id != branch.pk:
            self.add_error('employee', 'Choose an active employee in the selling branch.')
        employees = list(values.get('employees', []))
        if branch and any(employee.user.branch_id != branch.pk for employee in employees):
            self.add_error('employees', 'Choose active employees in the selling branch.')
        values['employee'] = employees[0] if employees else None
        if branch and values.get('reference') and Sale.objects.filter(branch=branch, reference__iexact=values['reference']).exists():
            self.add_error('reference', 'This invoice/reference is already recorded in the selling branch.')
        return values


def rows(scope):
    return Sale.objects.filter(organization=scope.organization).select_related('customer', 'inquiry', 'branch', 'employee__user', 'recorded_by').prefetch_related('employees__user', 'categories')


def serialize(row):
    return {'id': row.pk, 'customer': {'id': row.customer_id, 'name': row.customer.name, 'mobile': row.customer.mobile},
            'inquiry': {'id': row.inquiry_id, 'status': row.inquiry.status, 'requirements': row.inquiry.requirements} if row.inquiry else None,
            'project': {'id': row.project_id, 'name': row.project.name} if row.project else None,
            'branch': {'id': row.branch_id, 'name': row.branch.name},
            'employee': {'id': row.employee_id, 'name': row.employee.user.get_full_name() or row.employee.user.username} if row.employee else None,
            'employees': [{'id': e.pk, 'name': str(e)} for e in row.employees.all()] or ([{'id': row.employee_id, 'name': str(row.employee)}] if row.employee else []),
            'categories': [{'id': category.pk, 'name': category.name} for category in row.categories.all()],
            'date': row.date.isoformat(), 'reference': row.reference, 'amount': str(row.amount), 'notes': row.notes,
            'recorded_by': row.recorded_by.get_full_name() or row.recorded_by.username if row.recorded_by else 'Former user',
            'created_at': row.created_at.isoformat()}


@endpoint(['GET', 'POST'])
def sales(request):
    scope = request.scope
    if request.method == 'GET':
        queryset = dates(request, filtered_branch(request, rows(scope), 'branch_id'), 'date')
        for key, field in [('customer', 'customer_id'), ('inquiry', 'inquiry_id')]:
            if request.GET.get(key):
                queryset = queryset.filter(**{field: integer(request.GET[key], key)})
        search = request.GET.get('search', '').strip()
        if search:
            queryset = queryset.filter(Q(customer__name__icontains=search) | Q(customer__mobile__icontains=search) | Q(reference__icontains=search) | Q(categories__name__icontains=search)).distinct()
        if request.GET.get('employee'):
            employee_id = integer(request.GET['employee'], 'employee')
            queryset = queryset.filter(Q(employees__pk=employee_id) | Q(employee_id=employee_id)).distinct()
        if request.GET.get('category'): queryset = queryset.filter(categories__pk=integer(request.GET['category'], 'category')).distinct()
        return paginate(request, queryset, serialize)
    data = body(request)
    request_id = forms.UUIDField().clean(data.get('request_id'))
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    previous = rows(scope).filter(request_id=request_id).first()
    if previous:
        if previous.request_fingerprint != digest or previous.recorded_by_id != request.user.pk:
            raise InvalidRequest('This sale request reference was already used with different details.')
        return JsonResponse(serialize(previous))
    form = valid(SaleForm(data, scope=scope))
    try:
        with transaction.atomic():
            inquiry = form.cleaned_data.get('inquiry')
            if inquiry:
                inquiry = Inquiry.objects.select_for_update().get(pk=inquiry.pk)
                if inquiry.status != 'Won':
                    changed = Inquiry.objects.filter(pk=inquiry.pk, version=inquiry.version).update(status='Won', loss_reason='', version=F('version') + 1)
                    if not changed:
                        raise InvalidRequest('This inquiry changed while saving. Refresh and retry the sale.')
                    InquiryStageChange.objects.create(inquiry=inquiry, from_stage=inquiry.status, to_stage='Won',
                        reason=f"Sale recorded: {form.cleaned_data['reference']}", changed_by=request.user,
                        request_id=uuid.uuid4(), request_fingerprint=digest)
                    CustomerActivity.objects.create(customer=form.cleaned_data['customer'], inquiry=inquiry, branch=form.cleaned_data['branch'],
                        recorded_by=request.user, is_initial=False, activity_type='Inquiry converted', occurred_at=timezone.now(),
                        notes=f"{inquiry.status} → Won. Sale reference: {form.cleaned_data['reference']}")
            row = form.save(commit=False)
            row.recorded_by = request.user
            row.request_id = request_id
            row.request_fingerprint = digest
            row.save()
            form.save_m2m()
            CustomerActivity.objects.create(customer=row.customer, inquiry=inquiry, branch=row.branch, recorded_by=request.user,
                is_initial=False, activity_type='Purchase recorded', occurred_at=timezone.now(),
                notes=f"Sale #{row.pk} · {row.reference} · NPR {row.amount}\n{row.notes}")
    except IntegrityError:
        previous = rows(scope).filter(request_id=request_id).first()
        if previous and previous.request_fingerprint == digest and previous.recorded_by_id == request.user.pk:
            return JsonResponse(serialize(previous))
        raise InvalidRequest('This sale conflicts with an existing invoice/reference. Refresh and check the saved sales before retrying.')
    return JsonResponse(serialize(rows(scope).get(pk=row.pk)), status=201)


@endpoint(['GET'])
def detail(request, pk):
    return JsonResponse(serialize(get_object_or_404(rows(request.scope), pk=pk)))
