"""Editable project spreadsheets. Every upload is one database transaction."""
import json
import re
import uuid
import logging
from datetime import date, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import (Project, Customer, User, Employee, Designation, ProjectType,
                     ProjectStage, ProjectContact, ProjectStageChange, ProjectActivity,
                     CustomForm, CustomFormSubmission, CustomFormRevision, CustomFormFile)
from .workspace_api import InvalidRequest, integer

FIELDS = {
    'Project name': 'name', 'Site address': 'site_address',
    'Expected quantity': 'expected_quantity', 'Quantity unit': 'quantity_unit',
    'Estimated value': 'estimated_value', 'Currency': 'currency',
    'Expected completion': 'expected_completion', 'Status': 'status', 'Notes': 'notes',
}
CONTACT_FIELDS = {'Name':'name', 'Organization':'organization_name', 'Address':'address',
                  'Phone':'mobile', 'Email':'email', 'Notes':'notes'}
HEADERS = ['Action','Project ID','Updated at','Organization','Project name','Customer ID',
           'Customer mobile','Customer name','Branch ID','Branch','Inquiry ID','Project type','Phase',
           'Site address','Expected quantity','Quantity unit','Expected items (JSON)',
           'Interested items (JSON)','Estimated value','Currency','Expected completion','Status','Notes',
           'Assigned employee ID','Assigned employee','Employee code','Employee email','Employee phone',
           'Employee designation','Contacts (JSON)','Custom forms (JSON)','Work assignments (JSON)',
           'Created at','Created by','Attachments (read only)','CSV escaped fields']
ALIASES = {'Deadline':'Expected completion', 'Interested items':'Interested items (JSON)',
           'Expected items':'Expected items (JSON)', 'Custom form data':'Custom forms (JSON)'}
STATUS_ALIASES = {'ongoing':'Active','in progress':'Active','talk on going':'Active',
                  'talk ongoing':'Active','not started':'Planned','hold':'On Hold',
                  'done':'Completed','canceled':'Cancelled'}


class ImportFailure(Exception):
    def __init__(self, errors):
        self.errors = errors


def text(value):
    return str(value if value is not None else '').strip()


def json_list(value, label):
    if not text(value):
        return []
    try:
        result = json.loads(value) if isinstance(value, str) else value
    except (ValueError, TypeError):
        raise InvalidRequest(f'{label}: use a JSON array; see the import guide examples.')
    if not isinstance(result, list) or len(result) > 100:
        raise InvalidRequest(f'{label}: use a JSON array with up to 100 entries.')
    return result


def export_row(project):
    # Caller already selects projects through the same organization/branch filters as the report.
    employee = project.assigned_employee
    custom = CustomFormSubmission.objects.filter(form__organization=project.organization,
        branch_id=project.branch_id, target_type='project', target_id=project.pk).select_related('form')
    works = project.work_items.select_related('assigned_employee__user').prefetch_related('assigned_employees__user','categories')
    record = {
        'Action':'update', 'Project ID':project.pk, 'Updated at':project.updated_at.isoformat(),
        'Organization':project.organization.name, 'Customer ID':project.customer_id,
        'Customer mobile':project.customer.mobile, 'Customer name':project.customer.name,
        'Branch ID':project.branch_id, 'Branch':project.branch.name, 'Inquiry ID':project.inquiry_id or '',
        'Project type':project.project_type.name if project.project_type else '',
        'Phase':project.stage.name if project.stage else '',
        'Expected items (JSON)':json.dumps(project.expected_items, ensure_ascii=False),
        'Interested items (JSON)':json.dumps(project.interested_materials, ensure_ascii=False),
        'Assigned employee ID':employee.pk if employee else '', 'Assigned employee':str(employee) if employee else '',
        'Employee code':employee.employee_code if employee else '', 'Employee email':employee.user.email if employee else '',
        'Employee phone':employee.phone if employee else '', 'Employee designation':employee.designation.name if employee else '',
        'Contacts (JSON)':json.dumps(list(project.contacts.values('role','name','organization_name','address','mobile','email','notes')), ensure_ascii=False),
        'Custom forms (JSON)':json.dumps([{'id':s.pk,'form_id':s.form_id,'form':s.form.name,
            'form_version_id':s.form_version_id,'revision':s.revision,'values':s.values} for s in custom], ensure_ascii=False),
        'Work assignments (JSON)':json.dumps([{'id':w.pk,'version':w.version,'title':w.title,
            'work_type':w.work_type,'priority':w.priority,'due_at':w.due_at.isoformat(),
            'calendar_end':w.calendar_end.isoformat() if w.calendar_end else '',
            'location':w.location,'latitude':str(w.latitude) if w.latitude is not None else '',
            'longitude':str(w.longitude) if w.longitude is not None else '', 'instructions':w.instructions,
            'inquiry':w.inquiry_id,'categories':list(w.categories.values_list('pk',flat=True)),
            'assigned_employees':[{'id':e.pk,'name':str(e)} for e in [w.assigned_employee,*w.assigned_employees.exclude(pk=w.assigned_employee_id)]]} for w in works], ensure_ascii=False),
        'Created at':project.created_at.isoformat(), 'Created by':project.created_by.username if project.created_by else '',
        'Attachments (read only)':json.dumps(list(project.attachments.values('id','original_name','caption')), ensure_ascii=False),
    }
    for heading, key in FIELDS.items():
        value = getattr(project,key)
        record[heading] = value.isoformat() if isinstance(value,date) else str(value) if value is not None else ''
    record['CSV escaped fields'] = json.dumps([key for key,value in record.items() if str(value).lstrip().startswith(('=', '+', '-', '@'))])
    return [record.get(heading,'') for heading in HEADERS]


def cell_parts(value):
    """Respect Excel's cell limit without dropping long form/item data."""
    value = str(value if value is not None else '')
    if len(value.encode('utf-16-le'))//2 <= 32767:
        return [value]
    return [value[index:index+15000] for index in range(0,len(value),15000)]


def editable_data(queryset):
    records=[export_row(project) for project in queryset]
    parts=[[cell_parts(value) for value in record] for record in records]
    extra=[(index,part) for index in range(len(HEADERS))
           for part in range(1,max((len(record[index]) for record in parts),default=1))]
    headers=[*HEADERS,*[f'{HEADERS[index]} (continued {part+1})' for index,part in extra]]
    values=[[record[index][0] for index in range(len(HEADERS))]+
            [record[index][part] if part<len(record[index]) else '' for index,part in extra] for record in parts]
    return headers,values


def normalize_record(raw):
    result = {}
    continuations = {}
    allowed = set(HEADERS) | {f'{role} {key}' for role in ('Company','Consultant','Contractor','Owner','Other') for key in CONTACT_FIELDS}
    canonical = {heading.casefold():heading for heading in allowed}
    aliases = {key.casefold():value for key,value in ALIASES.items()}
    for heading, value in raw.items():
        if heading is None:
            raise InvalidRequest('There are more cells than column headings.')
        continuation = re.fullmatch(r'(.*) \(continued (\d+)\)',text(heading),re.IGNORECASE)
        if continuation:
            base=canonical.get(continuation[1].casefold())
            part=int(continuation[2])
            if not base or not 2<=part<=1000 or part in continuations.get(base,{}):
                raise InvalidRequest('Invalid or duplicate continued column. Use the editable export headings.')
            continuations.setdefault(base,{})[part]=str(value or '')
            continue
        heading = aliases.get(text(heading).casefold(),canonical.get(text(heading).casefold(),text(heading)))
        numbered = re.fullmatch(r'expected (name|quantity|unit) ([1-9]\d*)',heading,re.IGNORECASE)
        if numbered:
            heading = f'Expected {numbered[1].lower()} {numbered[2]}'
        if not heading and not text(value):
            continue
        if heading not in allowed and not re.fullmatch(r'Expected (name|quantity|unit) [1-9]\d*',heading):
            raise InvalidRequest(f'Unknown column "{heading}". Use the current project import template.')
        if heading in result:
            raise InvalidRequest(f'Duplicate column "{heading}".')
        result[heading] = value
    for base,parts in continuations.items():
        if base not in result or sorted(parts)!=list(range(2,max(parts)+1)):
            raise InvalidRequest('A continued column is missing its base or another part.')
        result[base]=str(result[base] or '')+''.join(parts[index] for index in sorted(parts))
    for heading in json_list(result.get('CSV escaped fields',''),'CSV escaped fields'):
        if not isinstance(heading,str) or heading not in allowed:
            raise InvalidRequest('Invalid CSV escaped fields metadata. Download a fresh editable export.')
        value=result.get(heading)
        if isinstance(value,str) and value.startswith("'") and value[1:].lstrip().startswith(('=','+','-','@')):
            result[heading]=value[1:]
    return result


def named_catalog(model, scope, name):
    if not name:
        return None
    existing = model.objects.filter(organization=scope.organization,name__iexact=name).first()
    if existing:
        if not existing.active:
            raise InvalidRequest(f'"{name}" is inactive. Activate it before importing.')
        return existing
    record = model(organization=scope.organization,name=name)
    record.full_clean(); record.save()
    return record


def resolve_employee(scope, branch, value):
    if isinstance(value,str):
        value = {'name':value}
    if not isinstance(value,dict):
        raise InvalidRequest('Employee must be a name or an object with id/name/code/email.')
    allowed = {'id','name','code','email','phone','designation'}
    if set(value)-allowed:
        raise InvalidRequest('Unknown employee attributes: '+', '.join(sorted(set(value)-allowed)))
    employees = scope.employees.filter(user__branch=branch)
    name, code, email = (text(value.get(key)) for key in ('name','code','email'))
    if value.get('id'):
        matches = list(employees.filter(pk=integer(value['id'],'employee ID')))
    elif code:
        matches = list(employees.filter(employee_code__iexact=code))
    elif email:
        matches = list(employees.filter(user__email__iexact=email))
    else:
        matches = [employee for employee in employees if str(employee).casefold()==name.casefold()]
    if len(matches)>1:
        raise InvalidRequest(f'Employee "{name or code or email}" is ambiguous. Specify Assigned employee ID.')
    if matches:
        employee = matches[0]
        if not employee.user.is_active:
            raise InvalidRequest(f'Employee "{employee}" is inactive.')
        if name and str(employee).casefold()!=name.casefold():
            raise InvalidRequest('Employee ID/code/email and name do not match. Clear the existing identifier to create a new employee.')
        return employee
    if value.get('id'):
        raise InvalidRequest('Employee ID was not found in this active branch. Leave ID empty to create an employee by name.')
    if not name:
        raise InvalidRequest('Employee name is required to create a missing employee.')
    parts = name.rsplit(' ',1)
    designation_name = text(value.get('designation')) or 'Imported employee'
    designation = Designation.objects.filter(organization=scope.organization,name__iexact=designation_name).first()
    if not designation:
        designation = Designation(organization=scope.organization,name=designation_name)
        designation.full_clean(); designation.save()
    user = User(username='import_'+uuid.uuid4().hex,first_name=parts[0],last_name=parts[1] if len(parts)>1 else '',
                email=email,branch=branch,is_organization_user=False)
    user.set_unusable_password(); user.full_clean(); user.save()
    employee = Employee(user=user,designation=designation,employee_code=code,phone=text(value.get('phone')))
    employee.full_clean(); employee.save()
    return employee


def form_errors(form):
    return '; '.join(f'{key}: {" ".join(messages)}' for key,messages in form.errors.items())


def save_custom_forms(scope, actor, project, items):
    from .custom_form_api import save_answers, validate_files, target_label
    from .custom_form_schema import clean_answers
    seen = set()
    for item in items:
        if not isinstance(item,dict) or set(item)-{'id','form_id','form','form_version_id','revision','values'}:
            raise InvalidRequest('Custom forms: each entry needs form_id (or form name) and values.')
        current = None
        if item.get('id'):
            current = CustomFormSubmission.objects.select_for_update().filter(pk=integer(item['id'],'submission ID'),
                form__organization=scope.organization,target_type='project',target_id=project.pk,branch_id=project.branch_id).first()
            if not current or current.pk in seen:
                raise InvalidRequest('Custom form submission is missing, duplicated, or belongs to another project/branch.')
            seen.add(current.pk)
            if integer(item.get('revision'),'custom form revision',minimum=0)!=current.revision:
                raise InvalidRequest('Custom form answers changed after export. Export again before updating.')
            form,version = current.form,current.form_version
            if item.get('form_id') and integer(item['form_id'],'form ID')!=form.pk:
                raise InvalidRequest('Submission form ID does not match.')
            if item.get('form_version_id') and integer(item['form_version_id'],'form version')!=version.pk:
                raise InvalidRequest('Submission form version does not match.')
        else:
            forms = CustomForm.objects.filter(organization=scope.organization,target='project',active=True)
            if item.get('form_id'):
                forms = forms.filter(pk=integer(item['form_id'],'form ID'))
            else:
                forms = forms.filter(name__iexact=text(item.get('form')))
            matches = list(forms.select_related('published'))
            if len(matches)!=1 or not matches[0].published_id:
                raise InvalidRequest('Custom form was not found or is not published for projects.')
            form,version = matches[0],matches[0].published
            if item.get('form_version_id') and integer(item['form_version_id'],'form version')!=version.pk:
                raise InvalidRequest('Custom form version changed. Use the current published version.')
        values = clean_answers(version.schema,item.get('values'))
        file_ids = validate_files(scope,form,project.branch,version,values,current)
        if current and current.values==values:
            continue
        if current:
            current.values=values; current.revision+=1; current.updated_by=actor; current.save()
        else:
            current=CustomFormSubmission.objects.create(form=form,form_version=version,branch=project.branch,target_type='project',
                target_id=project.pk,target_label=target_label(project,'project'),values=values,request_id=uuid.uuid4(),
                fingerprint=uuid.uuid4().hex,created_by=actor,updated_by=actor)
        if CustomFormFile.objects.filter(pk__in=file_ids).filter(Q(submission__isnull=True)|Q(submission=current)).update(submission=current)!=len(file_ids):
            raise InvalidRequest('A custom form attachment belongs to another submission.')
        save_answers(current,values)
        CustomFormRevision.objects.create(submission=current,values=values,actor=actor,reason='Project spreadsheet import')


def save_work_assignments(scope, actor, project, items):
    from .models import WorkItem
    from .work_api import WorkForm, event
    seen = set()
    for item in items:
        allowed = {'id','version','title','work_type','priority','due_at','calendar_end','location','latitude','longitude',
                   'instructions','inquiry','categories','assigned_employees'}
        if not isinstance(item,dict) or set(item)-allowed:
            raise InvalidRequest('Work assignments: invalid or unknown fields.')
        current = None
        if item.get('id'):
            current = WorkItem.objects.select_for_update().filter(pk=integer(item['id'],'work ID'),project=project,branch=project.branch).first()
            if not current or current.pk in seen:
                raise InvalidRequest('Work assignment is missing, duplicated, or belongs to another project/branch.')
            seen.add(current.pk)
            if integer(item.get('version'),'work version',minimum=0)!=current.version:
                raise InvalidRequest('Work assignment changed after export. Export again before updating.')
        team = item.get('assigned_employees',[])
        if not isinstance(team,list) or not 1<=len(team)<=100:
            raise InvalidRequest('Work assignments need one or more assigned_employees.')
        employees = list(dict.fromkeys(resolve_employee(scope,project.branch,person).pk for person in team))
        payload = {key:value for key,value in item.items() if key not in ('id','version','assigned_employees')}
        payload.update(branch=project.branch_id,customer=project.customer_id,project=project.pk,
                       assigned_employee=employees[0],assigned_employees=employees,
                       request_id=str(current.request_id) if current else str(uuid.uuid4()))
        if current:
            initial={key:getattr(current,key+'_id') if key in ('branch','customer','project','inquiry','assigned_employee') else
                     list(current.categories.values_list('pk',flat=True)) if key=='categories' else
                     list(current.assigned_employees.values_list('pk',flat=True)) if key=='assigned_employees' else getattr(current,key)
                     for key in WorkForm.Meta.fields}
            initial.update(payload); payload=initial
        form = WorkForm(payload,instance=current,scope=scope)
        if not form.is_valid():
            raise InvalidRequest('Work assignment: '+form_errors(form))
        work=form.save(commit=False)
        work.organization=scope.organization
        if current:
            work.version+=1
        else:
            work.created_by=actor; work.request_fingerprint=uuid.uuid4().hex
        work.save(); form.save_m2m(); work.assigned_employees.add(work.assigned_employee_id)
        event(work,'Imported' if current else 'Assigned',actor,'Project spreadsheet import')


def import_row(scope, actor, raw, seen, warnings):
    from .project_api import ProjectForm, rows
    from .customer_api import normalize_mobile
    data = normalize_record(raw)
    action=text(data.get('Action')).casefold() or 'create'
    if action not in ('create','update'):
        raise InvalidRequest('Action must be create or update. Exported rows use update.')
    if text(data.get('Organization')) and text(data['Organization'])!=scope.organization.name:
        raise InvalidRequest('Organization does not match the selected workspace.')
    project=None
    if action=='update':
        project=rows(scope).select_for_update().filter(pk=integer(data.get('Project ID'),'Project ID for update')).first()
        if not project:
            raise InvalidRequest('Project ID was not found in your accessible branches.')
        if text(data.get('Updated at')):
            exported=parse_datetime(text(data['Updated at']))
            if not exported or exported!=project.updated_at:
                raise InvalidRequest('Project changed after export. Export again before updating.')
    elif text(data.get('Project ID')):
        raise InvalidRequest('Use Action=update with Project ID; leave Project ID empty to create.')
    customer = project.customer if project else None
    if text(data.get('Customer ID')):
        customer=Customer.objects.filter(organization=scope.organization,pk=integer(data['Customer ID'],'Customer ID'),status='Active').first()
        if not customer:
            raise InvalidRequest('Customer ID was not found or is inactive.')
        if text(data.get('Customer mobile')) and normalize_mobile(text(data['Customer mobile']))!=customer.mobile:
            raise InvalidRequest('Customer ID and Customer mobile refer to different customers.')
    elif text(data.get('Customer mobile')):
        mobile=normalize_mobile(text(data['Customer mobile']))
        customer=Customer.objects.filter(organization=scope.organization,mobile=mobile).first()
    elif not customer:
        raise InvalidRequest('Customer mobile (or Customer ID) is required.')
    branches=scope.branches.filter(status='Active')
    if text(data.get('Branch ID')):
        branch=branches.filter(pk=integer(data['Branch ID'],'Branch ID')).first()
        if branch and text(data.get('Branch')) and text(data['Branch']).casefold() not in (branch.name.casefold(),branch.code.casefold()):
            raise InvalidRequest('Branch ID and Branch name do not match.')
    elif text(data.get('Branch')):
        matches=list(branches.filter(Q(name__iexact=text(data['Branch']))|Q(code__iexact=text(data['Branch']))))
        if len(matches)>1:
            raise InvalidRequest('Branch name is ambiguous; specify Branch ID.')
        branch=matches[0] if matches else None
    else:
        branch=branches.filter(pk=project.branch_id if project else customer.branch_id if customer else scope.branch_id).first()
        if not branch and branches.count()==1:
            branch=branches.first()
    if not branch:
        raise InvalidRequest('Specify an active Branch or Branch ID available to your account.')
    if not customer:
        if not text(data.get('Customer name')):
            raise InvalidRequest(f'Customer mobile {mobile} was not found. Add Customer name to create the customer, or use an existing mobile.')
        customer=Customer(organization=scope.organization,branch=branch,name=text(data['Customer name']),mobile=mobile)
        customer.full_clean(); customer.save()
    if customer.status!='Active':
        raise InvalidRequest('Customer is inactive. Activate the customer before importing.')
    name=text(data.get('Project name', project.name if project else ''))
    key=('id',project.pk) if project else ('new',customer.pk,name.casefold())
    if key in seen:
        raise InvalidRequest('Duplicate project in this file.')
    seen.add(key)
    duplicate=Project.objects.filter(organization=scope.organization,customer=customer,name__iexact=name)
    if project:
        duplicate=duplicate.exclude(pk=project.pk)
    if duplicate.exists():
        raise InvalidRequest('This project already exists for the customer. Use its Project ID and Action=update.')
    payload={key:getattr(project,key+'_id') if key in ('customer','inquiry','branch','project_type','stage','assigned_employee') else getattr(project,key)
             for key in ProjectForm.Meta.fields} if project else {'currency':'NPR','status':'Planned'}
    payload.update(name=name,customer=customer.pk,branch=branch.pk)
    for heading,key in FIELDS.items():
        if heading in data:
            payload[key]=text(data[heading])
    if 'Expected completion' in data and text(data['Expected completion']):
        value=text(data['Expected completion'])
        if re.fullmatch(r'\d{5}(?:\.0+)?',value):
            payload['expected_completion']=(date(1899,12,30)+timedelta(days=int(float(value)))).isoformat()
    if 'Status' in data:
        status=text(data['Status']) or 'Planned'
        normalized=next((value for value,_ in Project.STATUS if value.casefold()==status.casefold()),STATUS_ALIASES.get(status.casefold()))
        if not normalized:
            raise InvalidRequest('Status must be Planned, Active, On Hold, Completed or Cancelled. Put construction progress text in Phase.')
        if normalized.casefold()!=status.casefold():
            warnings.append(f'Status "{status}" mapped to {normalized}. Original status retained in Notes.')
            payload['notes']=(payload.get('notes','')+'\nImported status: '+status).strip()
        payload['status']=normalized
    for heading,key,model in [('Project type','project_type',ProjectType),('Phase','stage',ProjectStage)]:
        if heading in data:
            record=named_catalog(model,scope,text(data[heading])); payload[key]=record.pk if record else None
    if 'Inquiry ID' in data:
        payload['inquiry']=text(data['Inquiry ID']) or None
    if any(heading in data for heading in ('Assigned employee ID','Assigned employee','Employee code','Employee email')):
        descriptor={'id':text(data.get('Assigned employee ID')),'name':text(data.get('Assigned employee')),
                    **{key:text(data.get(heading)) for key,heading in [('code','Employee code'),('email','Employee email'),('phone','Employee phone'),('designation','Employee designation')]}}
        employee=resolve_employee(scope,branch,descriptor) if any(descriptor[key] for key in ('id','name','code','email')) else None
        payload['assigned_employee']=employee.pk if employee else None
    if 'Expected items (JSON)' in data:
        payload['expected_items']=json_list(data['Expected items (JSON)'],'Expected items')
    numbered={int(match[2]) for heading in data if (match:=re.fullmatch(r'Expected (name|quantity|unit) ([1-9]\d*)',heading))}
    if numbered:
        if payload.get('expected_items'):
            raise InvalidRequest('Use either Expected items (JSON) or numbered expected item columns, not both.')
        payload['expected_items']=[{key:text(data.get(f'Expected {key} {index}')) for key in ('name','quantity','unit')}
                                   for index in sorted(numbered) if any(text(data.get(f'Expected {key} {index}')) for key in ('name','quantity','unit'))]
    for item in payload.get('expected_items') or []:
        if isinstance(item,dict) and set(item)-{'name','quantity','unit'}:
            raise InvalidRequest('Expected items only support name, quantity and unit; remove unknown item fields.')
    if 'Interested items (JSON)' in data:
        raw_interest=text(data['Interested items (JSON)'])
        payload['interested_materials']=json_list(raw_interest,'Interested items') if raw_interest.startswith('[') else [item.strip() for item in re.split(r'[|\n]',raw_interest) if item.strip()]
    if payload.get('expected_quantity') and not payload.get('quantity_unit') and not payload.get('expected_items'):
        match=re.fullmatch(r'([\d.]+)\s*([A-Za-z][\w /²³.-]*)',payload['expected_quantity'])
        if match:
            payload['expected_quantity'],payload['quantity_unit']=match.groups()
    old_stage=project.stage.name if project and project.stage else ''
    if project and project.branch_id!=branch.pk and (project.work_items.exists() or CustomFormSubmission.objects.filter(target_type='project',target_id=project.pk,form__organization=scope.organization).exists()):
        raise InvalidRequest('This project has linked work or custom forms. Keep its branch unchanged.')
    if project and project.customer_id!=customer.pk and project.work_items.exists():
        raise InvalidRequest('This project has linked work. Keep its customer unchanged.')
    form=ProjectForm(payload,instance=project,scope=scope)
    if not form.is_valid():
        raise InvalidRequest(form_errors(form))
    saved=form.save(commit=False); saved.organization=scope.organization
    if not project:
        saved.created_by=actor
    saved.save()
    contacts=None
    if 'Contacts (JSON)' in data:
        contacts=json_list(data['Contacts (JSON)'],'Contacts')
    elif any(f'{role} {key}' in data for role in ('Company','Consultant','Contractor','Owner','Other') for key in CONTACT_FIELDS):
        contacts=list(saved.contacts.values('role','name','organization_name','address','mobile','email','notes'))
        for role in ('Company','Consultant','Contractor','Owner','Other'):
            if any(f'{role} {heading}' in data for heading in CONTACT_FIELDS):
                previous=next((item for item in contacts if item['role']==role),{'role':role})
                previous.update({key:text(data[f'{role} {heading}']) for heading,key in CONTACT_FIELDS.items() if f'{role} {heading}' in data})
                contacts=[item for item in contacts if item['role']!=role]
                if any(value for key,value in previous.items() if key!='role'):
                    contacts.append(previous)
    if contacts is not None:
        prepared=[]
        for item in contacts:
            if not isinstance(item,dict) or set(item)-{'role',*CONTACT_FIELDS.values()}:
                raise InvalidRequest('Contacts: unknown fields; use role, name, organization_name, address, mobile, email and notes.')
            contact=ProjectContact(project=saved,**item); contact.full_clean(); prepared.append(contact)
        saved.contacts.all().delete()
        for contact in prepared:
            contact.save()
    for column,handler in [('Custom forms (JSON)',save_custom_forms),('Work assignments (JSON)',save_work_assignments)]:
        if column in data:
            handler(scope,actor,saved,json_list(data[column],column))
    if project:
        new_stage=saved.stage.name if saved.stage else ''
        if old_stage!=new_stage:
            ProjectStageChange.objects.create(project=saved,from_stage=old_stage,to_stage=new_stage,reason='Spreadsheet import',changed_by=actor)
        ProjectActivity.objects.create(project=saved,activity_type='Project updated',notes='Project updated by spreadsheet import.',occurred_at=timezone.now(),recorded_by=actor)
    return saved.pk, bool(project)


def import_records(scope, actor, records):
    from .project_api import seed
    if not records:
        raise ImportFailure(['The file has no project rows.'])
    if len(records)>5000:
        raise ImportFailure(['Import up to 5,000 projects per file.'])
    errors=[]; warnings=[]; seen=set(); ids=[]; created=updated=0
    with transaction.atomic():
        seed(scope)
        for number,raw in enumerate(records,2):
            number=getattr(raw,'source_row',number)
            try:
                with transaction.atomic():
                    row_warnings=list(getattr(raw,'import_warnings',[]))
                    pk,is_update=import_row(scope,actor,raw,seen,row_warnings)
                    ids.append(pk); updated+=int(is_update); created+=int(not is_update)
                    warnings.extend(f'Row {number}: {message}' for message in row_warnings)
            except (InvalidRequest,ValidationError) as error:
                message=error.message if isinstance(error,InvalidRequest) else '; '.join(error.messages)
                errors.append(f'Row {number}: {message}')
            except Exception as error:
                logging.getLogger(__name__).exception('Project import row %s failed; rolling back the upload',number)
                raise ImportFailure([*errors,f'Row {number}: saving failed. No changes from this upload were saved. Check the linked records or contact your administrator.']) from error
        if errors:
            raise ImportFailure(errors)
    return {'created':created,'updated':updated,'ids':ids,'warnings':warnings}
