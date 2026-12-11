"""Shared organization product-interest catalog; this is not an inventory catalog."""
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from .models import ProductCategory
from .workspace_api import endpoint, body, InvalidRequest

DEFAULTS = ['Tiles', 'Marble', 'Flooring', 'Sanitaryware', 'Bathroom fittings', 'Kitchen fittings', 'Furnishing', 'Other']


def category_for(organization, name):
    name = ' '.join(name.split())
    existing = ProductCategory.objects.filter(organization=organization, name__iexact=name).first()
    if existing: return existing
    try:
        with transaction.atomic():
            return ProductCategory.objects.create(organization=organization, name=name)
    except IntegrityError:
        return ProductCategory.objects.get(organization=organization, name__iexact=name)


@endpoint(['GET', 'POST'])
def categories(request):
    organization = request.scope.organization
    if request.method == 'POST':
        name = body(request).get('name')
        if not isinstance(name, str): raise InvalidRequest('Enter a product/category name.')
        name = ' '.join(name.split())
        if not name or len(name) > 200 or any(ord(char) < 32 for char in name):
            raise InvalidRequest('Enter a product/category name of 1-200 characters.')
        row = category_for(organization, name)
        if not row.active: raise InvalidRequest('This category is inactive. Ask an administrator to reactivate it.')
        return JsonResponse({'id': row.pk, 'name': row.name})
    for name in DEFAULTS: category_for(organization, name)
    result = ProductCategory.objects.filter(organization=organization, active=True)
    if request.GET.get('search'): result = result.filter(name__icontains=request.GET['search'].strip())
    return JsonResponse({'results': list(result.values('id', 'name'))})


def selection_input(data, plural, singular):
    """Old clients can still send one employee; new arrays are authoritative."""
    data = data.copy()
    if plural not in data:
        data[plural] = [data[singular]] if data.get(singular) else []
    else:
        data[singular] = ''
    return data


def save_inquiry_selections(form, inquiry):
    form.save_m2m()
    if 'categories' not in form.data and inquiry.interested_in.strip():
        inquiry.categories.add(category_for(inquiry.customer.organization, inquiry.interested_in))
