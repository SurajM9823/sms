"""Organization customer directory. Mobile identity is shared across branches."""
import re
from django import forms
from django.core.exceptions import ValidationError
from django.core.exceptions import PermissionDenied
from django.db import transaction, IntegrityError
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from .models import Customer, CustomerType
from .workspace_api import endpoint, body, valid, paginate, filtered_branch, dates, InvalidRequest

DEFAULT_CUSTOMER_TYPES = ['Homeowner', 'Contractor', 'Architect', 'Interior Designer', 'Builder / Developer', 'Dealer / Retailer', 'Business']


def type_names(scope):
    names = {name.casefold(): name for name in DEFAULT_CUSTOMER_TYPES}
    names.update({name.casefold(): name for name in CustomerType.objects.filter(organization=scope.organization).values_list('name', flat=True)})
    return sorted(names.values(), key=str.casefold)


@endpoint(['GET', 'POST'])
def customer_types(request):
    scope = request.scope
    if request.method == 'GET':
        return JsonResponse({'results': type_names(scope)})
    name = body(request).get('name')
    if not isinstance(name, str):
        raise InvalidRequest('Enter a customer type name.', {'name': ['A name is required.']})
    name = ' '.join(name.split())
    if not name or len(name) > 80:
        raise InvalidRequest('Customer type must contain 1 to 80 characters.', {'name': ['Enter 1 to 80 characters.']})
    if name.casefold() == 'all':
        raise InvalidRequest('Choose a more specific customer type name.')
    existing = next((value for value in type_names(scope) if value.casefold() == name.casefold()), None)
    if existing:
        return JsonResponse({'name': existing})
    try:
        with transaction.atomic():
            created = CustomerType.objects.create(organization=scope.organization, name=name)
    except IntegrityError:
        created = CustomerType.objects.get(organization=scope.organization, name__iexact=name)
    return JsonResponse({'name': created.name}, status=201)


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
        self.type_names = type_names(scope)

    def clean_customer_type(self):
        value = self.cleaned_data['customer_type']
        canonical = next((name for name in self.type_names if name.casefold() == value.casefold()), None)
        if canonical is None:
            raise ValidationError('Select an existing customer type or add a custom type first.')
        return canonical

    def clean_mobile(self):
        mobile = normalize_mobile(self.cleaned_data['mobile'])
        if Customer.objects.filter(organization=self.instance.organization, mobile=mobile).exclude(pk=self.instance.pk).exists():
            raise ValidationError('A customer with this mobile number already exists in your organization.')
        return mobile


def serialize(customer, scope):
    from .map_locations import map_url
    return {'id': customer.pk, 'address_map_url': map_url(customer.address), 'delivery_map_url': map_url(customer.delivery_address),
            'contact_people':[{key:getattr(person,key) for key in ('id','name','role','company','address','phone_numbers')} for person in customer.contact_people.all()],
            **{key: getattr(customer, key) for key in CustomerForm.Meta.fields if key != 'branch'},
            'branch': {'id': customer.branch_id, 'name': customer.branch.name},
            'projects': [{'id': p.pk, 'name': p.name, 'status': p.status, 'stage': p.stage.name if p.stage else None, 'estimated_value': str(p.estimated_value) if p.estimated_value is not None else None} for p in customer.projects.select_related('stage').all()],
            'created_at': customer.created_at.isoformat(), 'updated_at': customer.updated_at.isoformat(),
            'can_edit': scope.owner or customer.branch_id == scope.branch_id}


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
    return JsonResponse(serialize(customer, request.scope), status=200 if instance else 201)


@endpoint(['GET', 'POST'])
def customers(request):
    if request.method == 'POST':
        return save(request)
    rows = dates(request, Customer.objects.filter(organization=request.scope.organization).select_related('branch').prefetch_related('contact_people'), 'created_at__date')
    rows = filtered_branch(request, rows, 'branch_id')
    search = request.GET.get('search', '').strip()
    if search:
        try:
            search = normalize_mobile(search)
        except ValidationError:
            pass
    if search:
        rows = rows.filter(Q(name__icontains=search) | Q(mobile__icontains=search) | Q(company__icontains=search) | Q(address__icontains=search) | Q(delivery_address__icontains=search))
    for key in ['status', 'customer_type']:
        value = request.GET.get(key)
        if value and value != 'all':
            if key == 'status' and value not in dict(Customer._meta.get_field(key).choices):
                raise InvalidRequest(f'Invalid {key.replace("_", " ")}.')
            rows = rows.filter(**{key: value})
    return paginate(request, rows, lambda customer: serialize(customer, request.scope))


@endpoint(['GET', 'PATCH'])
def customer_detail(request, pk):
    customer = get_object_or_404(Customer.objects.select_related('branch'), pk=pk, organization=request.scope.organization)
    if request.method == 'GET':
        return JsonResponse(serialize(customer, request.scope))
    # Shared discovery does not grant branch staff ownership-transfer/edit powers.
    if not request.scope.owner and customer.branch_id != request.scope.branch_id:
        raise PermissionDenied
    return save(request, customer)
