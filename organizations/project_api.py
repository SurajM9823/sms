"""Configurable project bank and project-opportunity workflow."""
from django import forms
from django.db.models import Q
from django.db import IntegrityError, transaction
from django.http import JsonResponse, FileResponse
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from decimal import Decimal, InvalidOperation
import hashlib
import csv, zipfile, xml.etree.ElementTree as ET
from .models import Project, ProjectType, ProjectStage, Customer, Inquiry, ProjectContact, ProjectActivity, ProjectStageChange, ProjectAttachment, CustomerActivity
from .workspace_api import endpoint, body, valid, paginate, integer, filtered_branch, InvalidRequest, dates
from .workspace_exports import export_response
from .workspace_imports import tabular_rows

DEFAULT_TYPES = ['Residential', 'Commercial', 'Renovation', 'Other']
DEFAULT_STAGES = ['Planning', 'Design', 'Measurement', 'Quotation', 'Execution', 'Completed']

def require_project_manager(scope):
    if not scope.owner and not scope.manage_employees:
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied

def seed(scope):
    for name in DEFAULT_TYPES:
        try:
            ProjectType.objects.get_or_create(organization=scope.organization, name=name)
        except IntegrityError:
            pass
    for i, name in enumerate(DEFAULT_STAGES):
        try:
            ProjectStage.objects.get_or_create(organization=scope.organization, name=name, defaults={'position': i})
        except IntegrityError:
            pass

class ProjectForm(forms.ModelForm):
    customer = forms.ModelChoiceField(queryset=Customer.objects.none())
    inquiry = forms.ModelChoiceField(queryset=Inquiry.objects.none(), required=False)
    class Meta:
        model = Project
        fields = ['customer','inquiry','branch','name','project_type','stage','site_address','expected_items','expected_quantity','quantity_unit','interested_materials','estimated_value','currency','expected_completion','status','notes','assigned_employee']
    def __init__(self, *args, scope, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['customer'].queryset = Customer.objects.filter(organization=scope.organization, status='Active')
        self.fields['inquiry'].queryset = Inquiry.objects.filter(customer__organization=scope.organization)
        self.fields['branch'].queryset = scope.branches.filter(status='Active')
        self.fields['project_type'].queryset = ProjectType.objects.filter(organization=scope.organization, active=True)
        self.fields['stage'].queryset = ProjectStage.objects.filter(organization=scope.organization, active=True)
        self.fields['assigned_employee'].queryset = scope.employees.filter(user__is_active=True)
    def clean(self):
        values = super().clean()
        items = values.get('expected_items') or []
        if not isinstance(items, list) or len(items) > 100:
            self.add_error('expected_items', 'Provide up to 100 expected items.')
        else:
            cleaned_items = []
            for item in items:
                if not isinstance(item, dict) or any(not isinstance(item.get(key), str) or not item[key].strip() or len(item[key]) > limit for key, limit in [('name', 300), ('quantity', 300), ('unit', 200)]):
                    self.add_error('expected_items', 'Each expected item needs a name, quantity and unit.')
                    break
                cleaned_items.append({key: item[key].strip() for key in ('name', 'quantity', 'unit')})
            values['expected_items'] = cleaned_items
        materials = values.get('interested_materials') or []
        if not isinstance(materials, list) or any(not isinstance(x, str) or not x.strip() or len(x) > 200 for x in materials):
            self.add_error('interested_materials', 'Choose valid interest categories (up to 200 characters each).')
        else:
            values['interested_materials'] = list(dict.fromkeys(x.strip() for x in materials))
        if values.get('inquiry') and values.get('customer') and values['inquiry'].customer_id != values['customer'].pk:
            self.add_error('inquiry', 'Choose an inquiry belonging to this customer.')
        branch, employee = values.get('branch'), values.get('assigned_employee')
        if employee and branch and employee.user.branch_id != branch.pk:
            self.add_error('assigned_employee', 'Choose an employee in the selected branch.')
        if values.get('expected_quantity') and not values.get('quantity_unit'):
            self.add_error('quantity_unit', 'Add a unit when entering expected quantity.')
        for field in ('estimated_value',):
            if values.get(field) is not None and values[field] < 0: self.add_error(field, 'Use a non-negative value.')
        return values

def save_project_contacts(project, data):
    """Replace the three report contacts when the structured project form is saved."""
    contacts = data.get('project_contacts')
    if contacts is None:
        return
    if not isinstance(contacts, dict):
        raise InvalidRequest('Provide valid company, consultant and contractor details.')
    for role in ('Company', 'Consultant', 'Contractor'):
        item = contacts.get(role.lower(), {})
        if not isinstance(item, dict):
            raise InvalidRequest('Provide valid project contact details.')
        values = {key: str(item.get(key, '') or '').strip() for key in ('name','organization_name','mobile','email','address','notes')}
        if role == 'Company' and not values['name']:
            values.update(name=project.organization.name, organization_name=project.organization.name,
                mobile=project.organization.phone, email=project.organization.email, address=project.organization.address[:4096])
        existing = project.contacts.filter(role=role)
        if values['name']:
            record = existing.first()
            if record:
                for key, value in values.items(): setattr(record, key, value)
                record.save()
                existing.exclude(pk=record.pk).delete()
            else:
                ProjectContact.objects.create(project=project, role=role, **values)
        else:
            existing.delete()

def expected_items_text(project):
    if project.expected_items:
        return '\n'.join(f"{item['name']}: {item['quantity']} {item['unit']}" for item in project.expected_items)
    return ' '.join(filter(None, [project.expected_quantity, project.quantity_unit]))


def custom_form_details(project):
    from .models import CustomFormSubmission
    submissions = CustomFormSubmission.objects.filter(form__organization=project.organization,
        target_type='project', target_id=project.pk, branch_id=project.branch_id).select_related('form_version').prefetch_related('answers').order_by('created_at', 'pk')
    result = []
    for submission in submissions:
        schema = submission.form_version.schema
        labels = {field['key']: field.get('label', field['key']) for field in schema.get('fields', [])}
        answers = '; '.join(f"{labels.get(answer.key, answer.key)}: {answer.text}" for answer in submission.answers.all())
        result.append(f"{schema.get('name', 'Custom form')} (#{submission.pk}): {answers}")
    return '\n'.join(result)


def serialize(p, detail=False):
    # Optional project sub-records must never prevent the core detail page from loading.
    try: contacts = list(p.contacts.values('id','role','name','organization_name','mobile','email','address','notes'))
    except Exception: contacts = []
    try: activities = [{'id': a.pk, 'type': a.activity_type, 'notes': a.notes, 'recorded_by': a.recorded_by.get_full_name() or a.recorded_by.username if a.recorded_by else 'Former user', 'occurred_at': a.occurred_at.isoformat()} for a in p.activities.select_related('recorded_by').all()[:50]]
    except Exception: activities = []
    try: history = [{'id': x.pk, 'from_stage': x.from_stage, 'to_stage': x.to_stage, 'reason': x.reason, 'changed_by': x.changed_by.get_full_name() or x.changed_by.username if x.changed_by else 'Former user', 'changed_at': x.changed_at.isoformat()} for x in p.stage_changes.select_related('changed_by').all()]
    except Exception: history = []
    data = {'id': p.pk, 'name': p.name, 'organization': {'id':p.organization_id,'name':p.organization.name}, 'customer': {'id': p.customer_id, 'name': p.customer.name, 'mobile': p.customer.mobile}, 'inquiry_id': p.inquiry_id, 'inquiry': {'id': p.inquiry_id, 'status': p.inquiry.status} if p.inquiry else None, 'branch': {'id': p.branch_id, 'name': p.branch.name}, 'project_type_id': p.project_type_id, 'stage_id': p.stage_id, 'project_type': p.project_type.name if p.project_type else None, 'stage': p.stage.name if p.stage else None, 'site_address': p.site_address, 'expected_items': p.expected_items or [], 'expected_display': expected_items_text(p), 'expected_quantity': str(p.expected_quantity) if p.expected_quantity is not None else None, 'quantity_unit': p.quantity_unit, 'interested_materials': p.interested_materials or [], 'estimated_value': str(p.estimated_value) if p.estimated_value is not None else None, 'currency': p.currency, 'expected_completion': p.expected_completion.isoformat() if p.expected_completion else None, 'status': p.status, 'notes': p.notes, 'assigned_employee': {'id': p.assigned_employee_id, 'name': p.assigned_employee.user.get_full_name() or p.assigned_employee.user.username} if p.assigned_employee else None, 'contacts': contacts, 'activities': activities, 'stage_history': history, 'created_at': p.created_at.isoformat(), 'updated_at': p.updated_at.isoformat()}
    from .map_locations import map_url
    data['map_url'] = map_url(p.site_address)
    data['custom_form_data'] = custom_form_details(p)
    if detail:
        data['attachments'] = [{'id': a.pk, 'name': a.original_name, 'caption': a.caption, 'uploaded_by': a.uploaded_by.get_full_name() or a.uploaded_by.username if a.uploaded_by else 'Former user', 'created_at': a.created_at.isoformat()} for a in p.attachments.select_related('uploaded_by')]
    return data

def rows(scope):
    return Project.objects.filter(organization=scope.organization, branch__in=scope.branches).select_related('customer','inquiry','branch','project_type','stage','assigned_employee__user')

def filtered_projects(request):
    queryset = filtered_branch(request, rows(request.scope), 'branch_id')
    queryset = dates(request, queryset, 'created_at__date')
    for parameter, field in [('status', 'status'), ('type', 'project_type__name'), ('customer', 'customer_id'), ('stage', 'stage__name'), ('assigned_employee', 'assigned_employee_id')]:
        if request.GET.get(parameter):
            value = integer(request.GET[parameter], parameter) if parameter in ('customer', 'assigned_employee') else request.GET[parameter]
            queryset = queryset.filter(**{field: value})
    if request.GET.get('search'):
        q = request.GET['search'].strip()
        queryset = queryset.filter(Q(name__icontains=q) | Q(customer__name__icontains=q) | Q(customer__mobile__icontains=q))
    return queryset

@endpoint(['GET'])
def export_projects(request):
    require_project_manager(request.scope)
    queryset = filtered_projects(request)
    if request.GET.get('format') not in ('csv','xlsx','print'): raise InvalidRequest('Choose csv, xlsx or print.')
    data=[]
    for index, p in enumerate(queryset, 1):
        form_details = custom_form_details(p)
        for row_index, (label, role) in enumerate([('Company Details','Company'),('Consultant Details','Consultant'),('Contractor Details','Contractor'),('Project Details',None)]):
            contact = p.contacts.filter(role=role).first() if role else None
            organization = p.organization
            name = (contact.name if contact else '') or (organization.name if role == 'Company' else '') or (p.name if role is None else '')
            address = (contact.address if contact else '') or (organization.address if role == 'Company' else '') or (p.site_address if role is None else '')
            phone = (contact.mobile if contact else '') or (organization.phone if role == 'Company' else '') or (p.customer.mobile if role is None else '')
            email = (contact.email if contact else '') or (organization.email if role == 'Company' else '')
            contact_person = (contact.organization_name if contact else '') or (organization.name if role == 'Company' else '')
            remarks = f'Phase: {p.stage.name if p.stage else "-"}; Status: {p.status}' if role is None else (contact.notes if contact else '')
            customer = p.customer
            data.append((index if row_index == 0 else '',p.created_at.date().isoformat() if row_index == 0 else '',label,name,address,contact_person,phone,email,p.name,expected_items_text(p),', '.join(p.interested_materials or []),p.estimated_value or '',customer.name,customer.mobile,p.stage.name if p.stage else '',p.status,remarks,form_details,p.expected_completion.isoformat() if p.expected_completion else ''))
    return export_response(request,'Master Project Report',['S.N.','Date','Particulars','Name','Address','Contact Person','Contact No.','E-Mail Address','Project','Expected','Interested','Total','Customer','Customer Contact No.','Phase','Status','Remarks','Custom form data','Deadline'],data,grouped_report=True)

@endpoint(['POST'])
@transaction.atomic
def import_projects(request):
    scope=request.scope; require_project_manager(scope); upload=request.FILES.get('file')
    if not upload: raise InvalidRequest('Choose a CSV or Excel file.')
    seed(scope)
    try: records=tabular_rows(upload)
    except (ValueError, UnicodeError, zipfile.BadZipFile, KeyError, IndexError, csv.Error, ET.ParseError): raise InvalidRequest('The uploaded file is invalid or unreadable.')
    required={'Project name','Customer mobile'}
    if not records: raise InvalidRequest('The file has no project rows.')
    missing=required-set(records[0]);
    if missing: raise InvalidRequest('Missing required columns: '+', '.join(sorted(missing)))
    branch=scope.branches.filter(status='Active').first()
    if not branch: raise InvalidRequest('No active branch is available.')
    errors=[]; prepared=[]; seen=set()
    for index,data in enumerate(records,2):
        name=str(data.get('Project name','')).strip(); mobile=''.join(ch for ch in str(data.get('Customer mobile','')) if ch.isdigit())
        customer=Customer.objects.filter(organization=scope.organization,mobile=mobile).first()
        if not name: errors.append(f'Row {index}: Project name is required.')
        if not customer: errors.append(f'Row {index}: Customer mobile {mobile or "(blank)"} was not found.')
        type_name=str(data.get('Project type','')).strip(); stage_name=str(data.get('Phase','')).strip()
        ptype=ProjectType.objects.filter(organization=scope.organization, name__iexact=type_name, active=True).first() if type_name else None
        stage=ProjectStage.objects.filter(organization=scope.organization, name__iexact=stage_name, active=True).first() if stage_name else None
        if type_name and not ptype: errors.append(f'Row {index}: Project type "{type_name}" was not found.')
        if stage_name and not stage: errors.append(f'Row {index}: Phase "{stage_name}" was not found.')
        try: value=Decimal(str(data.get('Estimated value','')).strip()) if str(data.get('Estimated value','')).strip() else None
        except InvalidOperation: errors.append(f'Row {index}: Estimated value must be numeric.'); value=None
        try: completion=parse_date(str(data.get('Expected completion','')).strip()) if str(data.get('Expected completion','')).strip() else None
        except ValueError: completion=None
        if data.get('Expected completion') and not completion: errors.append(f'Row {index}: Expected completion must be YYYY-MM-DD.')
        if customer and Project.objects.filter(organization=scope.organization, customer=customer, name__iexact=name).exists(): errors.append(f'Row {index}: This project already exists for the customer.')
        key=(customer.pk if customer else None, name.casefold())
        if key in seen: errors.append(f'Row {index}: Duplicate project in this file.')
        seen.add(key)
        if value is not None and (not value.is_finite() or value < 0 or value >= Decimal('1000000000000') or value.as_tuple().exponent < -2): errors.append(f'Row {index}: Estimated value must be a non-negative amount with at most two decimal places.')
        if (str(data.get('Status','')).strip() or 'Planned') not in dict(Project.STATUS): errors.append(f'Row {index}: Invalid status.')
        payload = {'name': name, 'customer': customer.pk if customer else '', 'branch': branch.pk, 'project_type': ptype.pk if ptype else '', 'stage': stage.pk if stage else '', 'site_address': str(data.get('Site address','')).strip(), 'expected_quantity': str(data.get('Expected quantity','')).strip(), 'quantity_unit': str(data.get('Quantity unit','')).strip(), 'estimated_value': str(data.get('Estimated value','')).strip(), 'currency': str(data.get('Currency','')).strip() or 'NPR', 'expected_completion': str(data.get('Expected completion','')).strip(), 'status': str(data.get('Status','')).strip() or 'Planned', 'notes': str(data.get('Notes','')).strip(), 'interested_materials': []}
        form = ProjectForm(payload, scope=scope)
        if not form.is_valid():
            for field, messages in form.errors.items(): errors.append(f'Row {index}: {field}: {" ".join(messages)}')
        prepared.append(form)
    if errors: return JsonResponse({'error':'Import validation failed. No projects were created.','row_errors':errors},status=400)
    created=[]
    for form in prepared:
        project = form.save(commit=False)
        project.organization = scope.organization
        project.created_by = request.user
        project.save()
        created.append(project)
    return JsonResponse({'created':len(created),'ids':[x.pk for x in created]},status=201)

@endpoint(['GET','POST'])
def projects(request):
    scope = request.scope; seed(scope)
    if request.method == 'GET':
        queryset = filtered_projects(request)
        return paginate(request, queryset, serialize)
    data = body(request)
    organization_id = data.pop('organization', None)
    if organization_id:
        from .organization_access import available_organizations
        organization = available_organizations(request.user).filter(pk=integer(organization_id, 'organization')).first()
        if not organization:
            raise InvalidRequest('Choose an organization available to your account.')
        from .workspace_api import Scope
        scope = Scope(request.user, organization.pk)
    data['project_contacts'] = data.get('project_contacts', {})
    form = valid(ProjectForm(data, scope=scope))
    row = form.save(commit=False); row.organization = scope.organization; row.created_by = request.user
    if row.interested_materials is None:
        row.interested_materials = []
    if row.customer.organization_id != scope.organization.pk:
        raise InvalidRequest('Choose a customer from your organization.', {'customer': ['Invalid customer.']})
    if row.branch.organization_id != scope.organization.pk:
        raise InvalidRequest('Choose a branch from your organization.', {'branch': ['Invalid branch.']})
    try:
        with transaction.atomic():
            row.save()
            save_project_contacts(row, data)
    except IntegrityError as error:
        detail = str(error).split('\n')[0][:240]
        raise InvalidRequest('This project could not be saved.', {'project': [f'Database constraint: {detail}']})
    return JsonResponse(serialize(rows(scope).get(pk=row.pk), detail=True), status=201)


@endpoint(['POST'])
@transaction.atomic
def convert_inquiry(request, pk):
    scope = request.scope
    inquiry = get_object_or_404(
        Inquiry.objects.select_for_update().select_related('customer', 'branch').filter(
            customer__organization=scope.organization, branch__in=scope.branches
        ),
        pk=pk,
    )
    from .follow_up_api import require_work
    require_work(scope, inquiry)

    existing = Project.objects.filter(organization=scope.organization, inquiry=inquiry).first()
    if existing:
        return JsonResponse({'created': False, 'project': serialize(existing)})
    if inquiry.status == 'Lost':
        raise InvalidRequest('A lost inquiry cannot be converted into a project.')
    if inquiry.customer.status != 'Active':
        raise InvalidRequest('Activate the customer before converting this inquiry.')

    topic = inquiry.interested_in.strip() or inquiry.requirements.strip()
    name = f'{inquiry.customer.name} - {topic}'[:200] if topic else f'{inquiry.customer.name} - Inquiry #{inquiry.pk}'
    materials = list(inquiry.categories.values_list('name', flat=True))
    if not materials:
        materials = [value.strip() for value in inquiry.interested_in.split(',') if value.strip()]
    planning_stage, _ = ProjectStage.objects.get_or_create(
        organization=scope.organization, name='Planning', defaults={'position': 0},
    )
    project = Project.objects.create(
        organization=scope.organization,
        customer=inquiry.customer,
        inquiry=inquiry,
        branch=inquiry.branch,
        name=name,
        stage=planning_stage,
        site_address=inquiry.customer.delivery_address or inquiry.customer.address,
        interested_materials=materials,
        estimated_value=inquiry.estimated_value,
        assigned_employee=inquiry.assigned_employee,
        notes=f'Created from inquiry #{inquiry.pk}: {inquiry.requirements}'[:4000],
        created_by=request.user,
    )
    from django.utils import timezone
    CustomerActivity.objects.create(
        customer=inquiry.customer, inquiry=inquiry, branch=inquiry.branch, recorded_by=request.user,
        is_initial=False, activity_type='Inquiry converted', occurred_at=timezone.now(),
        notes=f'Created project #{project.pk}: {project.name}',
    )
    return JsonResponse({'created': True, 'project': serialize(project)}, status=201)


@endpoint(['GET','PATCH'])
def detail(request, pk):
    row = get_object_or_404(rows(request.scope), pk=pk)
    if request.method == 'PATCH':
        require_project_manager(request.scope)
        data = body(request)
        initial = {key: getattr(row, key + '_id') if key in ('customer','inquiry','branch','project_type','stage','assigned_employee') else getattr(row, key) for key in ProjectForm.Meta.fields}
        initial.update(data)
        old_stage = row.stage.name if row.stage else ''
        old_status, old_employee = row.status, row.assigned_employee_id
        old_employee_name = str(row.assigned_employee) if row.assigned_employee else 'Unassigned'
        form = valid(ProjectForm(initial, instance=row, scope=request.scope))
        with transaction.atomic():
            row = form.save()
            save_project_contacts(row, data)
            new_stage = row.stage.name if row.stage else ''
            if old_stage != new_stage:
                ProjectStageChange.objects.create(project=row, from_stage=old_stage, to_stage=new_stage, reason=str(data.get('reason','')).strip(), changed_by=request.user)
            if old_status != row.status or old_employee != row.assigned_employee_id:
                from django.utils import timezone
                ProjectActivity.objects.create(project=row, activity_type='Project updated', notes=f'Status: {old_status} -> {row.status}. Employee: {old_employee_name} -> {str(row.assigned_employee) if row.assigned_employee else "Unassigned"}.', occurred_at=timezone.now(), recorded_by=request.user)
    return JsonResponse(serialize(rows(request.scope).get(pk=row.pk), detail=True))

@endpoint(['POST'])
@transaction.atomic
def contact(request, pk):
    require_project_manager(request.scope); project = get_object_or_404(rows(request.scope), pk=pk); data = body(request)
    contacts=data.get('contacts',[data])
    if not isinstance(contacts,list) or not 1<=len(contacts)<=50:raise InvalidRequest('Provide between 1 and 50 contacts.')
    prepared=[]
    for item in contacts:
        if not isinstance(item,dict):raise InvalidRequest('Provide valid contact details.')
        if any(not str(item.get(k,'')).strip() for k in ('role','name')):raise InvalidRequest('Contact role and name are required for every contact.')
        if item.get('role') not in dict(ProjectContact.ROLE_CHOICES):raise InvalidRequest('Choose a valid contact role.')
        record=ProjectContact(project=project,**{key:str(item.get(key,'')).strip() for key in ['role','name','organization_name','mobile','email','address','notes']})
        record.full_clean();prepared.append(record)
    for record in prepared:record.save()
    return JsonResponse(serialize(rows(request.scope).get(pk=pk)), status=201)

@endpoint(['POST'])
def activity(request, pk):
    require_project_manager(request.scope); project = get_object_or_404(rows(request.scope), pk=pk); data = body(request)
    if not str(data.get('activity_type','')).strip() or not str(data.get('notes','')).strip(): raise InvalidRequest('Activity type and notes are required.')
    from django.utils import timezone
    record = ProjectActivity(project=project, activity_type=str(data['activity_type']).strip(), notes=str(data['notes']).strip(), occurred_at=timezone.now(), recorded_by=request.user)
    record.full_clean(); record.save()
    return JsonResponse(serialize(rows(request.scope).get(pk=pk)), status=201)

@endpoint(['POST'])
@transaction.atomic
def change_stage(request, pk):
    require_project_manager(request.scope); project = get_object_or_404(rows(request.scope), pk=pk); data = body(request); name = str(data.get('stage','')).strip()
    stage = ProjectStage.objects.filter(organization=request.scope.organization, active=True, name=name).first()
    if not stage and name:
        stage = ProjectStage.objects.create(organization=request.scope.organization, name=name, position=ProjectStage.objects.filter(organization=request.scope.organization).count())
    if not stage: raise InvalidRequest('Enter a phase or choose an existing phase.')
    old = project.stage.name if project.stage else ''
    if old == name: return JsonResponse(serialize(project))
    project.stage = stage; project.save(update_fields=['stage','updated_at'])
    ProjectStageChange.objects.create(project=project, from_stage=old, to_stage=name, reason=str(data.get('reason','')).strip(), changed_by=request.user)
    return JsonResponse(serialize(rows(request.scope).get(pk=pk)))

@endpoint(['GET','POST'])
def catalogs(request):
    scope = request.scope; seed(scope)
    if request.method == 'POST':
        data = body(request); kind = data.get('kind'); name = str(data.get('name','')).strip()
        if not name or kind not in ('type','stage'): raise InvalidRequest('Provide a valid catalog name and kind.')
        model = ProjectType if kind == 'type' else ProjectStage
        obj, _ = model.objects.get_or_create(organization=scope.organization, name=name)
    saved = rows(scope)
    from .models import ProductCategory
    categories = set(ProductCategory.objects.filter(organization=scope.organization, active=True).values_list('name', flat=True))
    for materials in saved.values_list('interested_materials', flat=True):
        categories.update(materials or [])
    units = set(saved.exclude(quantity_unit='').values_list('quantity_unit', flat=True))
    for items in saved.values_list('expected_items', flat=True):
        units.update(item['unit'] for item in (items or []))
    return JsonResponse({'interest_categories': sorted(categories, key=str.casefold), 'units': sorted(units, key=str.casefold), 'types': list(ProjectType.objects.filter(organization=scope.organization, active=True).values('id','name')), 'stages': list(ProjectStage.objects.filter(organization=scope.organization, active=True).values('id','name','position'))})


@endpoint(['POST'])
def attachment_upload(request, pk):
    from pathlib import Path
    require_project_manager(request.scope)
    project = get_object_or_404(rows(request.scope), pk=pk)
    upload = request.FILES.get('file')
    if not upload or not 0 < upload.size <= 5 * 1024 * 1024:
        raise InvalidRequest('Choose an image or PDF up to 5 MB.')
    suffix = Path(upload.name).suffix.lower()
    header = upload.read(16)
    upload.seek(0)
    signatures = {'.pdf': header.startswith(b'%PDF-'), '.png': header.startswith(b'\x89PNG\r\n\x1a\n'),
                  '.jpg': header.startswith(b'\xff\xd8\xff'), '.jpeg': header.startswith(b'\xff\xd8\xff'),
                  '.webp': header.startswith(b'RIFF') and header[8:12] == b'WEBP'}
    if not signatures.get(suffix):
        raise InvalidRequest('Choose a valid PNG, JPEG, WebP image or PDF file.')
    digest = hashlib.sha256()
    for chunk in upload.chunks():
        digest.update(chunk)
    upload.seek(0)
    checksum = digest.hexdigest()
    previous = project.attachments.filter(sha256=checksum).first()
    if previous:
        return JsonResponse({'id': previous.pk, 'name': previous.original_name})
    caption = forms.CharField(max_length=500, required=False).clean(request.POST.get('caption', ''))
    record = ProjectAttachment(project=project, file=upload, original_name=Path(upload.name).name[:200],
                               caption=caption, sha256=checksum, uploaded_by=request.user)
    try:
        with transaction.atomic():
            locked = get_object_or_404(Project.objects.select_for_update().filter(
                organization=request.scope.organization, branch__in=request.scope.branches), pk=pk)
            existing = locked.attachments.filter(sha256=checksum).first()
            if existing:
                return JsonResponse({'id': existing.pk, 'name': existing.original_name})
            if locked.attachments.count() >= 20:
                raise InvalidRequest('A project can hold at most 20 attachments.')
            record.project = locked
            record.save()
    except Exception:
        if record.file.name and record.file._committed:
            record.file.delete(save=False)
        raise
    return JsonResponse({'id': record.pk, 'name': record.original_name}, status=201)


@endpoint(['GET'])
def attachment_download(request, pk, attachment_id):
    from pathlib import Path
    project = get_object_or_404(rows(request.scope), pk=pk)
    attachment = get_object_or_404(ProjectAttachment, pk=attachment_id, project=project)
    image_types = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp'}
    preview = request.GET.get('preview') == '1'
    suffix = Path(attachment.original_name).suffix.lower()
    preview_type = image_types.get(suffix) if preview else None
    if preview and suffix == '.pdf':
        preview_type = 'application/pdf'
    try:
        response = FileResponse(attachment.file.open('rb'), as_attachment=not bool(preview_type),
                                filename=attachment.original_name, content_type=preview_type or 'application/octet-stream')
    except FileNotFoundError:
        raise InvalidRequest('This attachment is unavailable. Contact the administrator.')
    response['X-Content-Type-Options'] = 'nosniff'
    response['Content-Security-Policy'] = "default-src 'none'"
    return response

