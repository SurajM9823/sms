"""Configurable project bank and project-opportunity workflow."""
from django import forms
from django.db.models import Q
from django.db import IntegrityError, transaction
from django.http import JsonResponse, FileResponse
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from decimal import Decimal, InvalidOperation
import hashlib
import csv, io, zipfile, xml.etree.ElementTree as ET
from .models import Project, ProjectType, ProjectStage, Customer, Inquiry, ProjectContact, ProjectActivity, ProjectStageChange, ProjectAttachment, CustomerActivity
from .workspace_api import endpoint, body, valid, paginate, integer, filtered_branch, InvalidRequest, dates
from .workspace_exports import export_response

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
        fields = ['customer','inquiry','branch','name','project_type','stage','site_address','expected_quantity','quantity_unit','interested_materials','estimated_value','currency','expected_completion','status','notes','assigned_employee']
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
        values['interested_materials'] = values.get('interested_materials') or []
        if values.get('inquiry') and values.get('customer') and values['inquiry'].customer_id != values['customer'].pk:
            self.add_error('inquiry', 'Choose an inquiry belonging to this customer.')
        branch, employee = values.get('branch'), values.get('assigned_employee')
        if employee and branch and employee.user.branch_id != branch.pk:
            self.add_error('assigned_employee', 'Choose an employee in the selected branch.')
        if values.get('expected_quantity') is not None and not values.get('quantity_unit'):
            self.add_error('quantity_unit', 'Add a unit when entering expected quantity.')
        for field in ('estimated_value', 'expected_quantity'):
            if values.get(field) is not None and values[field] < 0: self.add_error(field, 'Use a non-negative value.')
        return values

def serialize(p, detail=False):
    # Optional project sub-records must never prevent the core detail page from loading.
    try: contacts = list(p.contacts.values('id','role','name','organization_name','mobile','email','address','notes'))
    except Exception: contacts = []
    try: activities = [{'id': a.pk, 'type': a.activity_type, 'notes': a.notes, 'occurred_at': a.occurred_at.isoformat()} for a in p.activities.all()[:50]]
    except Exception: activities = []
    try: history = [{'id': x.pk, 'from_stage': x.from_stage, 'to_stage': x.to_stage, 'reason': x.reason, 'changed_at': x.changed_at.isoformat()} for x in p.stage_changes.all()]
    except Exception: history = []
    data = {'id': p.pk, 'name': p.name, 'customer': {'id': p.customer_id, 'name': p.customer.name, 'mobile': p.customer.mobile}, 'inquiry_id': p.inquiry_id, 'inquiry': {'id': p.inquiry_id, 'status': p.inquiry.status} if p.inquiry else None, 'branch': {'id': p.branch_id, 'name': p.branch.name}, 'project_type_id': p.project_type_id, 'stage_id': p.stage_id, 'project_type': p.project_type.name if p.project_type else None, 'stage': p.stage.name if p.stage else None, 'site_address': p.site_address, 'expected_quantity': str(p.expected_quantity) if p.expected_quantity is not None else None, 'quantity_unit': p.quantity_unit, 'interested_materials': p.interested_materials or [], 'estimated_value': str(p.estimated_value) if p.estimated_value is not None else None, 'currency': p.currency, 'expected_completion': p.expected_completion.isoformat() if p.expected_completion else None, 'status': p.status, 'notes': p.notes, 'assigned_employee': {'id': p.assigned_employee_id, 'name': p.assigned_employee.user.get_full_name() or p.assigned_employee.user.username} if p.assigned_employee else None, 'contacts': contacts, 'activities': activities, 'stage_history': history, 'created_at': p.created_at.isoformat(), 'updated_at': p.updated_at.isoformat()}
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
    data=((p.name,p.customer.name,p.customer.mobile,p.project_type.name if p.project_type else '',p.stage.name if p.stage else '',p.status,p.site_address,p.expected_quantity,p.quantity_unit,p.estimated_value,p.currency,p.expected_completion,p.notes) for p in queryset)
    return export_response(request,'Projects',['Project name','Customer','Mobile','Project type','Phase','Status','Site address','Expected quantity','Quantity unit','Estimated value','Currency','Expected completion','Notes'],data)

def _upload_rows(upload):
    if upload.name.lower().endswith('.csv'):
        return list(csv.DictReader(io.TextIOWrapper(upload.file, encoding='utf-8-sig')))
    if not upload.name.lower().endswith(('.xlsx','.xlsm')): raise InvalidRequest('Upload a CSV or Excel (.xlsx) file.')
    with zipfile.ZipFile(upload) as z:
        root=ET.fromstring(z.read('xl/worksheets/sheet1.xml')); ns={'m':'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
        shared=[]
        if 'xl/sharedStrings.xml' in z.namelist():
            sroot=ET.fromstring(z.read('xl/sharedStrings.xml')); shared=[''.join(x.itertext()) for x in sroot.findall('m:si',ns)]
        rows=[]
        for row in root.findall('.//m:row',ns):
            vals=[]
            for cell in row.findall('m:c',ns):
                column = ''.join(ch for ch in cell.get('r','') if ch.isalpha())
                offset = 0
                for ch in column: offset = offset * 26 + ord(ch.upper()) - 64
                if offset:
                    while len(vals) < offset - 1: vals.append('')
                value=cell.find('m:v',ns); text='' if value is None else value.text or ''
                if cell.get('t') == 'inlineStr': text = ''.join(cell.find('m:is',ns).itertext()) if cell.find('m:is',ns) is not None else ''
                if cell.get('t')=='s' and text.isdigit(): text=shared[int(text)]
                vals.append(text)
            rows.append(vals)
        if not rows: return []
        headers=[str(x).strip() for x in rows[0]]
        return [dict(zip(headers, row+['']*len(headers))) for row in rows[1:] if any(str(x).strip() for x in row)]

@endpoint(['POST'])
@transaction.atomic
def import_projects(request):
    scope=request.scope; require_project_manager(scope); upload=request.FILES.get('file')
    if not upload: raise InvalidRequest('Choose a CSV or Excel file.')
    seed(scope)
    try: records=_upload_rows(upload)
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
        return paginate(request, filtered_projects(request), serialize)
    data = body(request)
    form = valid(ProjectForm(data, scope=scope))
    row = form.save(commit=False); row.organization = scope.organization; row.created_by = request.user
    if row.interested_materials is None:
        row.interested_materials = []
    if row.customer.organization_id != scope.organization.pk:
        raise InvalidRequest('Choose a customer from your organization.', {'customer': ['Invalid customer.']})
    if row.branch.organization_id != scope.organization.pk:
        raise InvalidRequest('Choose a branch from your organization.', {'branch': ['Invalid branch.']})
    try:
        with transaction.atomic(): row.save()
    except IntegrityError as error:
        detail = str(error).split('\n')[0][:240]
        raise InvalidRequest('This project could not be saved.', {'project': [f'Database constraint: {detail}']})
    return JsonResponse(serialize(rows(scope).get(pk=row.pk)), status=201)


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
            new_stage = row.stage.name if row.stage else ''
            if old_stage != new_stage:
                ProjectStageChange.objects.create(project=row, from_stage=old_stage, to_stage=new_stage, reason=str(data.get('reason','')).strip(), changed_by=request.user)
            if old_status != row.status or old_employee != row.assigned_employee_id:
                from django.utils import timezone
                ProjectActivity.objects.create(project=row, activity_type='Project updated', notes=f'Status: {old_status} -> {row.status}. Employee: {old_employee_name} -> {str(row.assigned_employee) if row.assigned_employee else "Unassigned"}.', occurred_at=timezone.now(), recorded_by=request.user)
    return JsonResponse(serialize(rows(request.scope).get(pk=row.pk), detail=True))

@endpoint(['POST'])
def contact(request, pk):
    require_project_manager(request.scope); project = get_object_or_404(rows(request.scope), pk=pk); data = body(request)
    required = ['role', 'name']
    if any(not str(data.get(k, '')).strip() for k in required): raise InvalidRequest('Contact role and name are required.')
    if data.get('role') not in dict(ProjectContact.ROLE_CHOICES): raise InvalidRequest('Choose a valid contact role.')
    record = ProjectContact(project=project, **{k: str(data.get(k, '')).strip() for k in ['role','name','organization_name','mobile','email','address','notes']})
    record.full_clean(); record.save()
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
    return JsonResponse({'types': list(ProjectType.objects.filter(organization=scope.organization, active=True).values('id','name')), 'stages': list(ProjectStage.objects.filter(organization=scope.organization, active=True).values('id','name','position'))})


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
    image_type = image_types.get(Path(attachment.original_name).suffix.lower()) if request.GET.get('preview') == '1' else None
    try:
        response = FileResponse(attachment.file.open('rb'), as_attachment=not bool(image_type),
                                filename=attachment.original_name, content_type=image_type or 'application/octet-stream')
    except FileNotFoundError:
        raise InvalidRequest('This attachment is unavailable. Contact the administrator.')
    response['X-Content-Type-Options'] = 'nosniff'
    response['Content-Security-Policy'] = "default-src 'none'"
    return response
