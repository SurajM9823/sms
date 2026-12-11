"""Configurable project bank and project-opportunity workflow."""
from django import forms
from django.db.models import Q
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils.dateparse import parse_date
from decimal import Decimal, InvalidOperation
import csv, io, zipfile, xml.etree.ElementTree as ET
from .models import Project, ProjectType, ProjectStage, Customer, Inquiry, ProjectContact, ProjectActivity, ProjectStageChange
from .workspace_api import endpoint, body, valid, paginate, integer, filtered_branch, InvalidRequest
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
        if values.get('inquiry') and values.get('customer') and values['inquiry'].customer_id != values['customer'].pk:
            self.add_error('inquiry', 'Choose an inquiry belonging to this customer.')
        branch, employee = values.get('branch'), values.get('assigned_employee')
        if employee and branch and employee.user.branch_id != branch.pk:
            self.add_error('assigned_employee', 'Choose an employee in the selected branch.')
        if values.get('expected_quantity') is not None and not values.get('quantity_unit'):
            self.add_error('quantity_unit', 'Add a unit when entering expected quantity.')
        return values

def serialize(p):
    # Optional project sub-records must never prevent the core detail page from loading.
    try: contacts = list(p.contacts.values('id','role','name','organization_name','mobile','email','address','notes'))
    except Exception: contacts = []
    try: activities = [{'id': a.pk, 'type': a.activity_type, 'notes': a.notes, 'occurred_at': a.occurred_at.isoformat()} for a in p.activities.all()[:50]]
    except Exception: activities = []
    try: history = [{'id': x.pk, 'from_stage': x.from_stage, 'to_stage': x.to_stage, 'reason': x.reason, 'changed_at': x.changed_at.isoformat()} for x in p.stage_changes.all()]
    except Exception: history = []
    return {'id': p.pk, 'name': p.name, 'customer': {'id': p.customer_id, 'name': p.customer.name, 'mobile': p.customer.mobile}, 'inquiry_id': p.inquiry_id, 'branch': {'id': p.branch_id, 'name': p.branch.name}, 'project_type': p.project_type.name if p.project_type else None, 'stage': p.stage.name if p.stage else None, 'site_address': p.site_address, 'expected_quantity': str(p.expected_quantity) if p.expected_quantity is not None else None, 'quantity_unit': p.quantity_unit, 'interested_materials': p.interested_materials or [], 'estimated_value': str(p.estimated_value) if p.estimated_value is not None else None, 'currency': p.currency, 'expected_completion': p.expected_completion.isoformat() if p.expected_completion else None, 'status': p.status, 'notes': p.notes, 'assigned_employee': {'id': p.assigned_employee_id, 'name': p.assigned_employee.user.get_full_name() or p.assigned_employee.user.username} if p.assigned_employee else None, 'contacts': contacts, 'activities': activities, 'stage_history': history, 'created_at': p.created_at.isoformat(), 'updated_at': p.updated_at.isoformat()}

def rows(scope):
    return Project.objects.filter(organization=scope.organization).select_related('customer','branch','project_type','stage','assigned_employee__user')

def export_projects(request):
    scope=request.scope; queryset=rows(scope); queryset=filtered_branch(request, queryset, 'branch_id')
    require_project_manager(scope)
    if request.GET.get('from'): queryset=queryset.filter(created_at__date__gte=request.GET['from'])
    if request.GET.get('to'): queryset=queryset.filter(created_at__date__lte=request.GET['to'])
    if request.GET.get('status'): queryset=queryset.filter(status=request.GET['status'])
    if request.GET.get('type'): queryset=queryset.filter(project_type__name=request.GET['type'])
    if request.GET.get('format') not in ('csv','xlsx','print'): return JsonResponse({'error':'Choose csv, xlsx or print.'}, status=400)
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
                value=cell.find('m:v',ns); text='' if value is None else value.text or ''
                if cell.get('t')=='s' and text.isdigit(): text=shared[int(text)]
                vals.append(text)
            rows.append(vals)
        if not rows: return []
        headers=[str(x).strip() for x in rows[0]]
        return [dict(zip(headers, row+['']*len(headers))) for row in rows[1:] if any(str(x).strip() for x in row)]

@endpoint(['POST'])
def import_projects(request):
    scope=request.scope; require_project_manager(scope); upload=request.FILES.get('file')
    if not upload: raise InvalidRequest('Choose a CSV or Excel file.')
    records=_upload_rows(upload); required={'Project name','Customer mobile'}
    if not records: raise InvalidRequest('The file has no project rows.')
    missing=required-set(records[0]);
    if missing: raise InvalidRequest('Missing required columns: '+', '.join(sorted(missing)))
    branch=scope.branches.filter(status='Active').first()
    if not branch: raise InvalidRequest('No active branch is available.')
    errors=[]; prepared=[]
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
        completion=parse_date(str(data.get('Expected completion','')).strip()) if str(data.get('Expected completion','')).strip() else None
        if data.get('Expected completion') and not completion: errors.append(f'Row {index}: Expected completion must be YYYY-MM-DD.')
        if customer and Project.objects.filter(organization=scope.organization, customer=customer, name__iexact=name).exists(): errors.append(f'Row {index}: This project already exists for the customer.')
        prepared.append((name,customer,value,completion,data,ptype,stage))
    if errors: return JsonResponse({'error':'Import validation failed. No projects were created.','row_errors':errors},status=400)
    created=[]
    for name,customer,value,completion,data,ptype,stage in prepared:
        created.append(Project.objects.create(organization=scope.organization,customer=customer,branch=branch,name=name,project_type=ptype,stage=stage,site_address=str(data.get('Site address','')).strip(),estimated_value=value,currency=str(data.get('Currency','NPR')).strip() or 'NPR',expected_completion=completion,notes=str(data.get('Notes','')).strip(),status=str(data.get('Status','Planned')).strip() or 'Planned',created_by=request.user))
    return JsonResponse({'created':len(created),'ids':[x.pk for x in created]},status=201)

@endpoint(['GET','POST'])
def projects(request):
    scope = request.scope; seed(scope)
    if request.method == 'GET':
        queryset = filtered_branch(request, rows(scope), 'branch_id')
        if request.GET.get('customer'): queryset = queryset.filter(customer_id=integer(request.GET['customer'], 'customer'))
        if request.GET.get('status'): queryset = queryset.filter(status=request.GET['status'])
        if request.GET.get('search'):
            q = request.GET['search'].strip(); queryset = queryset.filter(Q(name__icontains=q) | Q(customer__name__icontains=q) | Q(customer__mobile__icontains=q))
        return paginate(request, queryset, serialize)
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

@endpoint(['GET','PATCH'])
def detail(request, pk):
    row = rows(request.scope).get(pk=pk)
    if request.method == 'PATCH':
        require_project_manager(request.scope)
        data = body(request)
        allowed=['name','site_address','notes','status','expected_completion','estimated_value','quantity_unit']
        for key in allowed:
            if key in data: setattr(row,key,data[key])
        row.save();
    return JsonResponse(serialize(rows(request.scope).get(pk=row.pk)))

@endpoint(['POST'])
def contact(request, pk):
    require_project_manager(request.scope); project = rows(request.scope).get(pk=pk); data = body(request)
    required = ['role', 'name']
    if any(not str(data.get(k, '')).strip() for k in required): raise InvalidRequest('Contact role and name are required.')
    if data.get('role') not in dict(ProjectContact.ROLE_CHOICES): raise InvalidRequest('Choose a valid contact role.')
    ProjectContact.objects.create(project=project, **{k: str(data.get(k, '')).strip() for k in ['role','name','organization_name','mobile','email','address','notes']})
    return JsonResponse(serialize(rows(request.scope).get(pk=pk)), status=201)

@endpoint(['POST'])
def activity(request, pk):
    require_project_manager(request.scope); project = rows(request.scope).get(pk=pk); data = body(request)
    if not str(data.get('activity_type','')).strip() or not str(data.get('notes','')).strip(): raise InvalidRequest('Activity type and notes are required.')
    from django.utils import timezone
    ProjectActivity.objects.create(project=project, activity_type=str(data['activity_type']).strip(), notes=str(data['notes']).strip(), occurred_at=timezone.now(), recorded_by=request.user)
    return JsonResponse(serialize(rows(request.scope).get(pk=pk)), status=201)

@endpoint(['POST'])
def change_stage(request, pk):
    require_project_manager(request.scope); project = rows(request.scope).get(pk=pk); data = body(request); name = str(data.get('stage','')).strip()
    stage = ProjectStage.objects.filter(organization=request.scope.organization, active=True, name=name).first()
    if not stage and name:
        stage = ProjectStage.objects.create(organization=request.scope.organization, name=name, position=ProjectStage.objects.filter(organization=request.scope.organization).count())
    if not stage: raise InvalidRequest('Enter a phase or choose an existing phase.')
    old = project.stage.name if project.stage else ''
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
