"""Organization customer directory. Mobile identity is shared across branches."""
import re
from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction, IntegrityError
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from .models import Customer
from .workspace_api import endpoint, body, valid, paginate, filtered_branch, InvalidRequest


def normalize_mobile(value):
    value = re.sub(r'[\s()\-]', '', str(value))
    if value.startswith('+977'):
        value = value[4:]
    elif value.startswith('00977'):
        value = value[5:]
    elif value.startswith('977') and len(value) == 13:
        value = value[3:]
    if not re.fullmatch(r'9[78][0-9]{8}', value):
        raise ValidationError('Enter a valid 10-digit Nepal mobile number starting with 97 or 98.')
    return value


class CustomerForm(forms.ModelForm):
    mobile = forms.CharField(max_length=30)

    class Meta:
        model = Customer
        fields = ['name', 'mobile', 'branch', 'customer_type', 'company', 'email', 'address', 'delivery_address', 'notes', 'status']

    def __init__(self, *args, scope, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['branch'].queryset = scope.branches
        self.instance.organization = scope.organization

    def clean_mobile(self):
        mobile = normalize_mobile(self.cleaned_data['mobile'])
        if Customer.objects.filter(organization=self.instance.organization, mobile=mobile).exclude(pk=self.instance.pk).exists():
            raise ValidationError('A customer with this mobile number already exists in your organization.')
        return mobile


def serialize(customer):
    return {'id': customer.pk, **{key: getattr(customer, key) for key in CustomerForm.Meta.fields if key != 'branch'},
            'branch': {'id': customer.branch_id, 'name': customer.branch.name},
            'created_at': customer.created_at.isoformat(), 'updated_at': customer.updated_at.isoformat()}


def save(request, instance=None):
    data = body(request)
    if instance:
        data = {**{key: getattr(instance, key + '_id' if key == 'branch' else key) for key in CustomerForm.Meta.fields}, **data}
    else:
        data.setdefault('customer_type', 'Homeowner')
        data.setdefault('status', 'Active')
    form = valid(CustomerForm(data, instance=instance, scope=request.scope))
    try:
        with transaction.atomic():
            customer = form.save()
    except IntegrityError:
        raise InvalidRequest('A customer with this mobile number already exists in your organization.', {'mobile': ['Use the existing customer record.']})
    return JsonResponse(serialize(customer), status=200 if instance else 201)


@endpoint(['GET', 'POST'])
def customers(request):
    if request.method == 'POST':
        return save(request)
    rows = Customer.objects.filter(branch__in=request.scope.branches, organization=request.scope.organization).select_related('branch')
    rows = filtered_branch(request, rows, 'branch_id')
    search = request.GET.get('search', '').strip()
    if search:
        rows = rows.filter(Q(name__icontains=search) | Q(mobile__icontains=search) | Q(company__icontains=search) | Q(address__icontains=search) | Q(delivery_address__icontains=search))
    for key in ['status', 'customer_type']:
        value = request.GET.get(key)
        if value and value != 'all':
            if value not in dict(Customer._meta.get_field(key).choices):
                raise InvalidRequest(f'Invalid {key.replace("_", " ")}.')
            rows = rows.filter(**{key: value})
    return paginate(request, rows, serialize)


@endpoint(['GET', 'PATCH'])
def customer_detail(request, pk):
    customer = get_object_or_404(Customer.objects.select_related('branch'), pk=pk, organization=request.scope.organization, branch__in=request.scope.branches)
    if request.method == 'GET':
        return JsonResponse(serialize(customer))
    return save(request, customer)
