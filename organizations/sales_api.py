"""Persistent sales summaries and sale-backed inquiry conversion."""
import hashlib
import json
import uuid
import csv
from decimal import Decimal
from zipfile import BadZipFile
import xml.etree.ElementTree as ET
from django import forms
from django.db import IntegrityError, transaction
from django.db.models import Q, F, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from .models import Sale, SaleItem, SaleChange, Customer, Inquiry, CustomerActivity, InquiryStageChange, Project, ProductCategory
from .inventory_service import prepare_bill, save_bill, stock_changes, line_data
from .models import InventoryProduct
from .product_categories_api import category_for, selection_input
from .workspace_api import endpoint, body, valid, paginate, integer, dates, filtered_branch, InvalidRequest
from .workspace_exports import export_response
from .workspace_imports import tabular_rows


class SaleForm(forms.ModelForm):
    request_id = forms.UUIDField()
    amount = forms.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0.00'))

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
        employees = scope.employees.filter(user__is_active=True, user__branch__status='Active')
        if self.instance.pk:
            employees = employees | self.instance.employees.all()
            if self.instance.employee_id:
                employees = employees | scope.employees.filter(pk=self.instance.employee_id)
        self.fields['employee'].queryset = employees
        self.fields['employees'].queryset = employees
        categories = ProductCategory.objects.filter(organization=scope.organization)
        if not self.data.get('_inventory'):categories=categories.filter(active=True)
        if self.instance.pk:
            categories = categories | ProductCategory.objects.filter(organization=scope.organization, sales=self.instance)
        self.fields['categories'].queryset = categories
        self.instance.organization = scope.organization

    def clean_amount(self):
        amount=self.cleaned_data['amount']
        if amount<=0 and not self.data.get('_inventory'):raise forms.ValidationError('Sale amount must be positive.')
        return amount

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
        existing_employee_ids = set(self.instance.employees.values_list('pk', flat=True)) if self.instance.pk else set()
        if self.instance.pk and self.instance.employee_id:
            existing_employee_ids.add(self.instance.employee_id)
        if employee and branch and employee.user.branch_id != branch.pk and employee.pk not in existing_employee_ids:
            self.add_error('employee', 'Choose an active employee in the selling branch.')
        employees = list(values.get('employees', []))
        if branch and any(employee.user.branch_id != branch.pk and employee.pk not in existing_employee_ids for employee in employees):
            self.add_error('employees', 'Choose active employees in the selling branch.')
        values['employee'] = employees[0] if employees else None
        duplicates = Sale.objects.filter(branch=branch, reference__iexact=values.get('reference', ''))
        if self.instance.pk:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        if branch and values.get('reference') and duplicates.exists():
            self.add_error('reference', 'This invoice/reference is already recorded in the selling branch.')
        return values


def rows(scope):
    return Sale.objects.filter(organization=scope.organization, branch__in=scope.branches).select_related(
        'customer', 'inquiry', 'branch', 'employee__user', 'recorded_by', 'voided_by',
    ).prefetch_related('employees__user', 'categories', 'items__category')


def serialize(row, scope=None, include_history=False):
    data = {'id': row.pk, 'customer': {'id': row.customer_id, 'name': row.customer.name, 'mobile': row.customer.mobile},
            'inquiry': {'id': row.inquiry_id, 'status': row.inquiry.status, 'requirements': row.inquiry.requirements} if row.inquiry else None,
            'project': {'id': row.project_id, 'name': row.project.name} if row.project else None,
            'branch': {'id': row.branch_id, 'name': row.branch.name},
            'employee': {'id': row.employee_id, 'name': row.employee.user.get_full_name() or row.employee.user.username} if row.employee else None,
            'employees': [{'id': e.pk, 'name': str(e)} for e in row.employees.all()] or ([{'id': row.employee_id, 'name': str(row.employee)}] if row.employee else []),
            'categories': [{'id': category.pk, 'name': category.name} for category in row.categories.all()],
            'items': [line_data(item) for item in row.items.all()],
            'is_inventory':row.is_inventory,'version':row.version,'subtotal':str(row.subtotal),'item_discount_total':str(row.item_discount_total),'discount_type':row.discount_type,'discount_value':str(row.discount_value),'bill_discount_amount':str(row.bill_discount_amount),
            'date': row.date.isoformat(), 'reference': row.reference, 'amount': str(row.amount), 'notes': row.notes,
            'recorded_by': row.recorded_by.get_full_name() or row.recorded_by.username if row.recorded_by else 'Former user',
            'created_at': row.created_at.isoformat(), 'is_voided': row.is_voided,
            'voided_at': row.voided_at.isoformat() if row.voided_at else None,
            'voided_by': row.voided_by.get_full_name() or row.voided_by.username if row.voided_by else None,
            'void_reason': row.void_reason,
            'can_correct': bool(scope and scope.manage_employees and not row.is_voided),
            'can_void': bool(scope and scope.manage_employees and not row.is_voided)}
    if include_history:
        data['changes'] = [{
            'id': change.pk, 'action': change.action, 'reason': change.reason,
            'before': change.before_data, 'after': change.after_data,
            'actor': change.actor.get_full_name() or change.actor.username if change.actor else 'Former user',
            'created_at': change.created_at.isoformat(),
        } for change in row.changes.select_related('actor')]
    return data


def require_sale_manager(scope):
    if not scope.manage_employees:
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied


def clean_sale_items(raw_items, categories):
    categories = {category.pk: category for category in categories}
    if raw_items is None:
        raw_items = [{'category': category.pk, 'quantity': '1', 'unit': ''} for category in categories.values()]
    if not isinstance(raw_items, list) or len(raw_items) > 100:
        raise InvalidRequest('Provide no more than 100 sale items.')

    quantity_field = forms.DecimalField(max_digits=14, decimal_places=3, min_value=Decimal('0.001'))
    unit_field = forms.CharField(max_length=30, required=False, strip=True)
    result = []
    seen = set()
    for item in raw_items:
        if not isinstance(item, dict):
            raise InvalidRequest('Each sale item must be an object.')
        category_id = integer(item.get('category'), 'item')
        category = categories.get(category_id)
        if not category:
            raise InvalidRequest('Select a product/material from this sale.')
        if category_id in seen:
            raise InvalidRequest('A product/material can only be listed once per sale.')
        seen.add(category_id)
        try:
            quantity = quantity_field.clean(item.get('quantity'))
            unit = unit_field.clean(item.get('unit', ''))
        except forms.ValidationError as error:
            raise InvalidRequest('Enter a positive quantity with no more than three decimal places, and a unit of up to 30 characters.') from error
        result.append({'category': category, 'name': category.name, 'quantity': quantity, 'unit': unit})

    if seen != set(categories):
        raise InvalidRequest('Add a quantity for every selected product/material.')
    return result


def save_sale_items(sale, items):
    sale.items.all().delete()
    SaleItem.objects.bulk_create([
        SaleItem(sale=sale, category=item['category'], name=item['name'],
                 quantity=item['quantity'], unit=item['unit'])
        for item in items
    ])


def sale_snapshot(row):
    employees = list(row.employees.order_by('pk').values_list('pk', flat=True))
    if not employees and row.employee_id:
        employees = [row.employee_id]
    return {
        'date': row.date.isoformat(),
        'reference': row.reference,
        'amount': str(row.amount),
        'notes': row.notes,
        'employees': employees,
        'categories': [{'id': category.pk, 'name': category.name} for category in row.categories.all()],
        'items':[line_data(item) for item in row.items.all()],
        'is_inventory':row.is_inventory,'version':row.version,'subtotal':str(row.subtotal),'item_discount_total':str(row.item_discount_total),'discount_type':row.discount_type,'discount_value':str(row.discount_value),'bill_discount_amount':str(row.bill_discount_amount),
    }


def export_sales(request, queryset):
    def sale_items(row):
        items = [f"{item.name}: {item.quantity} {item.unit}" + (f" @ NPR {item.unit_price}; item discount {item.discount_amount}; bill discount {item.bill_discount_share}; net {item.line_total}" if item.product_id else "").strip() for item in row.items.all()]
        return '; '.join(items) or '; '.join(category.name for category in row.categories.all())

    def sale_employees(row):
        employees = list(row.employees.all())
        if not employees and row.employee:
            employees = [row.employee]
        return '; '.join(str(employee) for employee in employees)

    return export_response(request, 'Sales', [
        'Date', 'Reference', 'Customer', 'Customer mobile', 'Branch', 'Amount', 'Subtotal NPR', 'Item discount NPR', 'Bill discount NPR', 'Bill type', 'Inquiry',
        'Project', 'Employees', 'Items', 'Notes', 'Status', 'Void reason',
    ], ((
        row.date, row.reference, row.customer.name, row.customer.mobile, row.branch.name,
        row.amount, row.subtotal if row.is_inventory else '',row.item_discount_total if row.is_inventory else '',row.bill_discount_amount if row.is_inventory else '', 'Inventory bill' if row.is_inventory else 'Historical summary', row.inquiry_id or '', row.project.name if row.project else '',
        sale_employees(row),
        sale_items(row), row.notes, 'Voided' if row.is_voided else 'Active', row.void_reason,
    ) for row in queryset))


def reason_value(data):
    try:
        reason = forms.CharField(max_length=1000, strip=True).clean(data.get('reason', ''))
    except forms.ValidationError as error:
        raise InvalidRequest('Provide a reason of 1-1000 characters.') from error
    if not reason:
        raise InvalidRequest('Provide a reason of 1-1000 characters.')
    return reason


def inquiry_conversion(inquiry, customer, branch, user, reference, digest):
    if not inquiry:
        return None
    inquiry = Inquiry.objects.select_for_update().get(pk=inquiry.pk)
    if inquiry.status != 'Won':
        changed = Inquiry.objects.filter(pk=inquiry.pk, version=inquiry.version).update(
            status='Won', loss_reason='', version=F('version') + 1,
        )
        if not changed:
            raise InvalidRequest('This inquiry changed while saving. Refresh and retry the sale.')
        InquiryStageChange.objects.create(
            inquiry=inquiry, from_stage=inquiry.status, to_stage='Won',
            reason=f'Sale recorded: {reference}', changed_by=user,
            request_id=uuid.uuid4(), request_fingerprint=digest,
        )
        CustomerActivity.objects.create(
            customer=customer, inquiry=inquiry, branch=branch, recorded_by=user,
            is_initial=False, activity_type='Inquiry converted', occurred_at=timezone.now(),
            notes=f'{inquiry.status} → Won. Sale reference: {reference}',
        )
    return inquiry


def import_sale_records(request):
    scope = request.scope
    if request.POST.get('inventory')=='true' or InventoryProduct.objects.filter(organization=scope.organization).exists():
        from .inventory_api import import_bills
        return import_bills(request)
    require_sale_manager(scope)
    upload = request.FILES.get('file')
    if not upload:
        raise InvalidRequest('Choose a CSV or Excel file.')
    if upload.size > 10 * 1024 * 1024:
        raise InvalidRequest('The import file must be 10 MB or smaller.')
    branch = get_object_or_404(
        scope.branches.filter(status='Active'),
        pk=integer(request.POST.get('branch'), 'branch'),
    )
    try:
        records = tabular_rows(upload)
    except (ValueError, UnicodeError, BadZipFile, KeyError, IndexError, csv.Error, ET.ParseError) as error:
        raise InvalidRequest('The uploaded file is invalid or unreadable.') from error
    if not records:
        raise InvalidRequest('The file has no sales rows.')

    required = {'Customer mobile', 'Date', 'Reference', 'Amount'}
    missing = required - set(records[0])
    if missing:
        raise InvalidRequest('Missing required columns: ' + ', '.join(sorted(missing)))
    if len(records) > 10000:
        raise InvalidRequest('Import no more than 10000 rows at a time.')

    errors = []
    sales_by_reference = {}
    quantity_field = forms.DecimalField(max_digits=14, decimal_places=3, min_value=Decimal('0.001'))
    for row_number, data in enumerate(records, 2):
        mobile = ''.join(char for char in str(data.get('Customer mobile') or '') if char.isdigit())
        matches = list(Customer.objects.filter(organization=scope.organization, mobile=mobile, status='Active')[:2]) if mobile else []
        customer = matches[0] if len(matches) == 1 else None
        if not customer:
            errors.append(f'Row {row_number}: Customer mobile {mobile or "(blank)"} was not found uniquely among active customers.')

        reference = str(data.get('Reference') or '').strip()
        if not reference or len(reference) > 100:
            errors.append(f'Row {row_number}: Reference is required and must be 100 characters or fewer.')
        date_text = str(data.get('Date') or '').strip()
        try:
            sale_date = parse_date(date_text)
        except ValueError:
            sale_date = None
        if not sale_date or sale_date > timezone.localdate():
            errors.append(f'Row {row_number}: Date must be a valid date no later than today (YYYY-MM-DD).')
        try:
            amount = forms.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0.01')).clean(data.get('Amount'))
        except forms.ValidationError:
            amount = None
            errors.append(f'Row {row_number}: Amount must be positive with no more than two decimal places.')

        inquiry = None
        inquiry_id = str(data.get('Inquiry ID') or '').strip()
        if inquiry_id:
            try:
                inquiry = Inquiry.objects.filter(customer__organization=scope.organization).get(pk=integer(inquiry_id, 'Inquiry ID'))
                if customer and inquiry.customer_id != customer.pk:
                    errors.append(f'Row {row_number}: Inquiry does not belong to the selected customer.')
            except (Inquiry.DoesNotExist, InvalidRequest, ValueError):
                errors.append(f'Row {row_number}: Inquiry ID was not found in this organization.')

        project = None
        project_name = str(data.get('Project name') or '').strip()
        if project_name and customer:
            project_matches = list(Project.objects.filter(
                organization=scope.organization, customer=customer, name__iexact=project_name,
            )[:2])
            if len(project_matches) != 1:
                errors.append(f'Row {row_number}: Project "{project_name}" was not found uniquely for this customer.')
            else:
                project = project_matches[0]

        employee_names = [name.strip() for name in str(data.get('Employee usernames') or '').split(';') if name.strip()]
        employee_ids = []
        for username in employee_names:
            employee = scope.employees.filter(
                user__username__iexact=username, user__is_active=True,
                user__branch=branch, user__branch__status='Active',
            ).first()
            if not employee:
                errors.append(f'Row {row_number}: Active employee username "{username}" was not found in branch {branch.name}.')
            else:
                employee_ids.append(employee.pk)

        notes = str(data.get('Notes') or '').strip()
        if len(notes) > 2000:
            errors.append(f'Row {row_number}: Notes must be 2000 characters or fewer.')
        item_name = ' '.join(str(data.get('Item / material') or '').split())
        item = None
        quantity_text = str(data.get('Quantity') or '').strip()
        unit = str(data.get('Unit') or '').strip()
        if item_name:
            if len(item_name) > 200:
                errors.append(f'Row {row_number}: Item/material names must be 200 characters or fewer.')
            try:
                quantity = quantity_field.clean(quantity_text or '1')
            except forms.ValidationError:
                quantity = None
                errors.append(f'Row {row_number}: Quantity must be positive with no more than three decimal places.')
            if len(unit) > 30:
                errors.append(f'Row {row_number}: Unit must be 30 characters or fewer.')
            if quantity is not None:
                item = {'name': item_name, 'quantity': quantity, 'unit': unit}
        elif quantity_text or unit:
            errors.append(f'Row {row_number}: Add an item/material before entering quantity or unit.')

        reference_key = reference.casefold()
        group_values = {
            'customer': customer,
            'date': sale_date,
            'amount': amount,
            'inquiry': inquiry,
            'project': project,
            'employees': employee_ids,
            'notes': notes,
        }
        existing_group = sales_by_reference.get(reference_key)
        if existing_group:
            comparison = {key: existing_group[key] for key in group_values}
            if comparison != group_values:
                errors.append(f'Row {row_number}: Sale fields must match other rows with reference "{reference}".')
            if item:
                existing_group['items'].append(item)
            existing_group['rows'].append(row_number)
        elif reference:
            if Sale.objects.filter(branch=branch, reference__iexact=reference).exists():
                errors.append(f'Row {row_number}: Reference "{reference}" already exists in branch {branch.name}.')
            sales_by_reference[reference_key] = {
                **group_values, 'reference': reference, 'items': [item] if item else [],
                'rows': [row_number],
            }

    if not sales_by_reference:
        errors.append('The file contains no valid sales.')

    prepared = []
    for sale_data in sales_by_reference.values():
        if not sale_data['customer'] or not sale_data['date'] or sale_data['amount'] is None:
            continue
        payload = {
            'request_id': str(uuid.uuid4()),
            'customer': sale_data['customer'].pk,
            'inquiry': sale_data['inquiry'].pk if sale_data['inquiry'] else '',
            'project': sale_data['project'].pk if sale_data['project'] else '',
            'branch': branch.pk,
            'employees': sale_data['employees'],
            'categories': [],
            'date': sale_data['date'].isoformat(),
            'reference': sale_data['reference'],
            'amount': str(sale_data['amount']),
            'notes': sale_data['notes'],
        }
        form = SaleForm(payload, scope=scope)
        if not form.is_valid():
            for field, messages in form.errors.items():
                errors.append(f'Rows {", ".join(map(str, sale_data["rows"]))}: {field}: {" ".join(messages)}')
        prepared.append((form, sale_data, payload))

    if errors:
        return JsonResponse({
            'error': 'Import validation failed. No sales were created.',
            'row_errors': errors[:500],
        }, status=400)

    try:
        with transaction.atomic():
            created = []
            for form, sale_data, payload in prepared:
                names = {}
                for item in sale_data['items']:
                    category = category_for(scope.organization, item['name'])
                    if not category.active:
                        raise InvalidRequest(f'Item/material "{item["name"]}" is inactive. Reactivate it before importing.')
                    names[category.pk] = category
                category_list = list(names.values())
                form.cleaned_data['categories'] = category_list
                digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
                inquiry = inquiry_conversion(
                    form.cleaned_data.get('inquiry'), form.cleaned_data['customer'],
                    branch, request.user, form.cleaned_data['reference'], digest,
                )
                sale = form.save(commit=False)
                sale.recorded_by = request.user
                sale.request_id = uuid.UUID(payload['request_id'])
                sale.request_fingerprint = digest
                sale.save()
                form.save_m2m()
                sale_items = []
                for item in sale_data['items']:
                    category = next(category for category in category_list if category.name.casefold() == item['name'].casefold())
                    sale_items.append({
                        'category': category, 'name': category.name,
                        'quantity': item['quantity'], 'unit': item['unit'],
                    })
                save_sale_items(sale, sale_items)
                CustomerActivity.objects.create(
                    customer=sale.customer, inquiry=inquiry, branch=sale.branch,
                    recorded_by=request.user, is_initial=False, activity_type='Purchase recorded',
                    occurred_at=timezone.now(),
                    notes=f'Sale #{sale.pk} · {sale.reference} · NPR {sale.amount}\n{sale.notes}',
                )
                created.append(sale.pk)
    except IntegrityError as error:
        raise InvalidRequest('Import conflicted with an existing invoice/reference. Check the sales list and retry.') from error
    return JsonResponse({'created': len(created), 'ids': created}, status=201)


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
            queryset = queryset.filter(
                Q(customer__name__icontains=search) | Q(customer__mobile__icontains=search) |
                Q(reference__icontains=search) | Q(categories__name__icontains=search) |
                Q(items__name__icontains=search),
            ).distinct()
        if request.GET.get('employee'):
            employee_id = integer(request.GET['employee'], 'employee')
            queryset = queryset.filter(Q(employees__pk=employee_id) | Q(employee_id=employee_id)).distinct()
        category=request.GET.get('category')
        if category=='uncategorized':queryset=queryset.filter(items__product__isnull=False,items__product__category__isnull=True).distinct()
        elif category:
            category_id=integer(category,'category');queryset=queryset.filter(Q(is_inventory=True,items__product__category_id=category_id)|Q(is_inventory=False,categories__pk=category_id)).distinct()
        if request.GET.get('department'):
            department=request.GET['department'];queryset=queryset.filter(Q(employees__department=department)|Q(employees__isnull=True,employee__department=department)).distinct()
        if request.GET.get('status')=='Active':queryset=queryset.filter(is_voided=False)
        if request.GET.get('status')=='Voided':queryset=queryset.filter(is_voided=True)
        sort=request.GET.get('sort','-date')
        if sort not in ('date','-date','amount','-amount','reference','-reference'):raise InvalidRequest('Choose a supported bill sort.')
        queryset=queryset.order_by(sort,'-pk')
        if request.GET.get('format') in ('csv', 'xlsx', 'print'):
            return export_sales(request, queryset)
        response=paginate(request, queryset, lambda row: serialize(row, scope));payload=json.loads(response.content)
        active=Sale.objects.filter(pk__in=queryset.values('pk'),is_voided=False)
        payload['summary']={'active_bills':active.count(),'active_net':str(active.aggregate(value=Sum('amount'))['value'] or Decimal('0.00'))}
        return JsonResponse(payload)
    data = body(request)
    request_id = forms.UUIDField().clean(data.get('request_id'))
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    previous = rows(scope).filter(request_id=request_id).first()
    if previous:
        if previous.request_fingerprint != digest or previous.recorded_by_id != request.user.pk:
            raise InvalidRequest('This sale request reference was already used with different details.')
        return JsonResponse(serialize(previous, scope))
    priced=isinstance(data.get('items'),list) and any(isinstance(item,dict) and 'product' in item for item in data['items'])
    bill=None
    if priced:
        items,bill=prepare_bill(scope,data)
        payload={**data,'amount':str(bill['amount']),'_inventory':True,'categories':list({item['category'].pk for item in items if item['category']})}
    else:
        if InventoryProduct.objects.filter(organization=scope.organization).exists():raise InvalidRequest('Select inventory products and quantities for new sales.')
        payload={key:value for key,value in data.items() if key!='_inventory'}
    form = valid(SaleForm(payload, scope=scope))
    if not priced:items = clean_sale_items(data.get('items'), form.cleaned_data['categories'])
    try:
        with transaction.atomic():
            inquiry = inquiry_conversion(
                form.cleaned_data.get('inquiry'), form.cleaned_data['customer'],
                form.cleaned_data['branch'], request.user, form.cleaned_data['reference'], digest,
            )
            row = form.save(commit=False)
            row.is_inventory=priced
            row.recorded_by = request.user
            row.request_id = request_id
            row.request_fingerprint = digest
            row.save()
            form.save_m2m()
            if priced:save_bill(row,items,bill,request.user,'Sale recorded')
            else:save_sale_items(row, items)
            CustomerActivity.objects.create(customer=row.customer, inquiry=inquiry, branch=row.branch, recorded_by=request.user,
                is_initial=False, activity_type='Purchase recorded', occurred_at=timezone.now(),
                notes=f"Sale #{row.pk} · {row.reference} · NPR {row.amount}\n{row.notes}")
    except IntegrityError:
        previous = rows(scope).filter(request_id=request_id).first()
        if previous and previous.request_fingerprint == digest and previous.recorded_by_id == request.user.pk:
            return JsonResponse(serialize(previous, scope))
        raise InvalidRequest('This sale conflicts with an existing invoice/reference. Refresh and check the saved sales before retrying.')
    return JsonResponse(serialize(rows(scope).get(pk=row.pk), scope), status=201)


@endpoint(['GET'])
def detail(request, pk):
    return JsonResponse(serialize(get_object_or_404(rows(request.scope), pk=pk), request.scope, include_history=True))


@endpoint(['POST'])
@transaction.atomic
def correct(request, pk):
    scope = request.scope
    require_sale_manager(scope)
    sale = get_object_or_404(rows(scope).select_for_update(), pk=pk)
    if sale.is_voided:
        raise InvalidRequest('A voided sale cannot be corrected.')
    data = body(request)
    reason = reason_value(data)
    before = sale_snapshot(sale)

    employee_ids = list(sale.employees.order_by('pk').values_list('pk', flat=True))
    if not employee_ids and sale.employee_id:
        employee_ids = [sale.employee_id]
    category_ids = list(sale.categories.order_by('pk').values_list('pk', flat=True))
    payload = {
        'request_id': str(uuid.uuid4()), 'customer': sale.customer_id,
        'inquiry': sale.inquiry_id or '', 'project': sale.project_id or '',
        'branch': sale.branch_id, 'employee': sale.employee_id or '',
        'employees': employee_ids, 'categories': category_ids,
        'date': sale.date.isoformat(), 'reference': sale.reference,
        'amount': str(sale.amount), 'notes': sale.notes,
    }
    for field in ('date', 'reference', 'amount', 'notes', 'employees', 'categories'):
        if field in data:
            payload[field] = data[field]
    bill=None
    if sale.is_inventory:
        expected=integer(data.get('version'),'sale version',minimum=0)
        if expected!=sale.version:raise InvalidRequest('This sale changed. Refresh before correcting it.')
        if 'items' not in data:raise InvalidRequest('Include all product lines when correcting a bill.')
        prepared,bill=prepare_bill(scope,{**data,'discount_type':data.get('discount_type',sale.discount_type),'discount_value':data.get('discount_value',str(sale.discount_value))},sale)
        payload.update(amount=str(bill['amount']),_inventory=True,categories=list({item['category'].pk for item in prepared if item['category']}))
    elif any(isinstance(item,dict) and 'product' in item for item in data.get('items',[])):
        raise InvalidRequest('Historical summary sales cannot be converted into stock bills. Void and create a new bill if appropriate.')
    form = SaleForm(payload, instance=sale, scope=scope)
    if not form.is_valid():
        raise InvalidRequest('Correct the highlighted sale details.', form.errors)
    items = prepared if bill is not None else clean_sale_items(data['items'], form.cleaned_data['categories']) if 'items' in data else None
    if 'categories' in data and 'items' not in data:
        raise InvalidRequest('Include a quantity and unit for each selected product/material.')

    updated = form.save(commit=False)
    if not Sale.objects.filter(pk=sale.pk,version=sale.version,is_voided=False).update(version=F('version')+1):raise InvalidRequest('This sale changed. Refresh and retry.')
    updated.version+=1
    updated.save()
    form.save_m2m()
    if bill is not None:save_bill(updated,items,bill,request.user,reason)
    elif items is not None:save_sale_items(updated, items)
    after = sale_snapshot(rows(scope).get(pk=updated.pk))
    SaleChange.objects.create(
        sale=updated, action='corrected', reason=reason,
        before_data=before, after_data=after, actor=request.user,
    )
    return JsonResponse(serialize(rows(scope).get(pk=updated.pk), scope, include_history=True))


@endpoint(['POST'])
@transaction.atomic
def void(request, pk):
    scope = request.scope
    require_sale_manager(scope)
    sale = get_object_or_404(rows(scope).select_for_update(), pk=pk)
    if sale.is_voided:
        raise InvalidRequest('This sale has already been voided.')
    data=body(request)
    reason = reason_value(data)
    if sale.is_inventory and integer(data.get('version'),'sale version',minimum=0)!=sale.version:raise InvalidRequest('This sale changed. Refresh before voiding it.')
    before = sale_snapshot(sale)
    if not Sale.objects.filter(pk=sale.pk,version=sale.version,is_voided=False).update(version=F('version')+1):raise InvalidRequest('This sale changed. Refresh and retry.')
    sale.version+=1
    if sale.is_inventory:stock_changes(sale,[],request.user,reason)
    sale.is_voided = True
    sale.voided_by = request.user
    sale.voided_at = timezone.now()
    sale.void_reason = reason
    sale.save(update_fields=['is_voided', 'voided_by', 'voided_at', 'void_reason'])
    SaleChange.objects.create(
        sale=sale, action='voided', reason=reason,
        before_data=before,
        after_data={'is_voided': True, 'voided_at': sale.voided_at.isoformat(), 'reason': reason},
        actor=request.user,
    )
    return JsonResponse(serialize(rows(scope).get(pk=sale.pk), scope, include_history=True))


@endpoint(['GET'])
def sales_import_template(request):
    require_sale_manager(request.scope)
    output_format = request.GET.get('format', 'csv')
    if output_format not in ('csv', 'xlsx'):
        raise InvalidRequest('Choose csv or xlsx.')
    request.GET = request.GET.copy()
    request.GET['format'] = output_format
    headers = [
        'Customer mobile', 'Date', 'Reference', 'Amount', 'Inquiry ID',
        'Project name', 'Employee usernames', 'Item / material', 'Quantity',
        'Unit', 'Notes',
    ]
    if request.GET.get('inventory')=='true' or InventoryProduct.objects.filter(organization=request.scope.organization).exists():
        headers=['Customer mobile','Date','Reference','SKU','Quantity','Unit price','Item discount type','Item discount value','Bill discount type','Bill discount value','Employee usernames','Inquiry ID','Project name','Notes']
    return export_response(request, 'Sales import template', headers, [])


@endpoint(['POST'])
@transaction.atomic
def import_sales(request):
    return import_sale_records(request)
