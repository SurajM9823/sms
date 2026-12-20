"""Atomic import of client follow-up notes, separate from dated task schedules."""
import csv
import hashlib
import json
import logging
import re
import uuid
from datetime import timezone as datetime_timezone
from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import (ClientFollowUpRecord, CustomerContact, Customer, CustomerActivity, Inquiry)
from .workspace_api import endpoint, integer, InvalidRequest, paginate, filtered_branch, dates
from .workspace_imports import tabular_rows
from .workspace_exports import export_response
from .project_grouped_import import clean, phone
from .project_spreadsheets import ImportFailure, resolve_employee
from .customer_api import normalize_mobile

HEADERS=['Sno','Contact Person','Company name','Contact No','Address','Status','Type of Project','Remarks',
         'Customer ID','Branch','Branch ID','Follow-up date','Next follow-up at','Next action','Priority',
         'Assigned employee','Assigned employee ID','Contact people (JSON)','Action','Record ID','Updated at','CSV escaped fields']
NORMALIZED={re.sub(r'[^a-z0-9]','',heading.casefold()):heading for heading in HEADERS}


def rows(scope):
    result=ClientFollowUpRecord.objects.filter(organization=scope.organization,branch__in=scope.branches).select_related('customer','branch','created_by','scheduled_follow_up__assigned_employee__user')
    return result if scope.manage_employees else result.filter(created_by=scope.user)


def serialize(record):
    schedule=record.scheduled_follow_up
    return {'id':record.pk,'customer_id':record.customer_id,'customer_name':record.customer.name,
            'customer_mobile':record.customer.mobile,'company_name':record.company_name,'address':record.address,
            'client_status':record.client_status,'project_type':record.project_type,'contacts':record.contacts,
            'remarks':record.remarks,'source_contact_text':record.source_contact_text,'source_phone_text':record.source_phone_text,
            'source_reference':record.source_reference,'branch':{'id':record.branch_id,'name':record.branch.name},
            'followed_at':record.followed_at.isoformat() if record.followed_at else None,
            'next_due_at':schedule.due_at.isoformat() if schedule else None,
            'inquiry_id':schedule.inquiry_id if schedule else None,'scheduled_follow_up_id':schedule.pk if schedule else None,
            'created_at':record.created_at.isoformat(),'updated_at':record.updated_at.isoformat()}


def filtered(request):
    queryset=filtered_branch(request,rows(request.scope),'branch_id')
    if request.GET.get('customer'):
        queryset=queryset.filter(customer_id=integer(request.GET['customer'],'customer'))
    for parameter,field in [('client_status','client_status'),('project_type','project_type')]:
        if request.GET.get(parameter):
            queryset=queryset.filter(**{field:request.GET[parameter]})
    if request.GET.get('search'):
        term=request.GET['search'].strip()
        queryset=queryset.filter(Q(customer__name__icontains=term)|Q(customer__mobile__icontains=term)|Q(company_name__icontains=term)|
            Q(address__icontains=term)|Q(remarks__icontains=term)|Q(source_contact_text__icontains=term)|Q(source_phone_text__icontains=term))
    return dates(request,queryset,'created_at__date')


@endpoint(['GET'])
def records(request):
    return paginate(request,filtered(request),serialize)


def parse_name(value):
    value=clean(value); role=''
    match=re.match(r'^(Owner|Engineer|Contractor|Supervisor|Client|Son|Daughter|Architect)\s*:\s*(.*)$',value,re.IGNORECASE)
    if match:
        role,value=match.groups()
    else:
        match=re.match(r'^\(([^)]+)\)\s*(.+)$',value)
        if match:
            role,value=match.groups()
        else:
            match=re.match(r'^(.*?)\s*\(([^)]+)\)\s*$',value)
            if match:
                value,role=match.groups()
            elif re.match(r'^Er\.\s*',value,re.IGNORECASE):
                role='Engineer'; value=re.sub(r'^Er\.\s*','',value,flags=re.IGNORECASE)
    return clean(value),clean(role)


def contacts_for(data):
    raw_names=clean(data.get('Contact Person')); raw_phones=clean(data.get('Contact No'))
    companies=[clean(value) for value in clean(data.get('Company name')).splitlines() if clean(value)]
    if clean(data.get('Contact people (JSON)')):
        try:
            contacts=json.loads(data['Contact people (JSON)'])
        except (ValueError,TypeError):
            raise InvalidRequest('Contact people (JSON) must be an array of name, role, company, address and phone_numbers objects.')
    else:
        names=[value.strip() for value in re.split(r'[\n;]',raw_names) if value.strip()]
        numbers=[normalize_mobile(phone(value.strip())) for value in re.split(r'[\n/,;]',raw_phones) if clean(value)]
        if not names:
            raise InvalidRequest('Contact Person is required.')
        if len(names)>1 and len(numbers)>len(names):
            raise InvalidRequest('More phone numbers than people: use Contact people (JSON) to specify who owns each number.')
        contacts=[]
        for index,value in enumerate(names):
            name,role=parse_name(value)
            contacts.append({'name':name,'role':role,
                'company':companies[index] if len(companies)==len(names) and len(names)>1 else '\n'.join(companies),
                'address':clean(data.get('Address')),
                'phone_numbers':numbers if len(names)==1 else [numbers[index]] if index<len(numbers) else []})
    if not isinstance(contacts,list) or not 1<=len(contacts)<=100:
        raise InvalidRequest('Provide between 1 and 100 contact people.')
    cleaned=[]
    for contact in contacts:
        if not isinstance(contact,dict) or set(contact)-{'name','role','company','address','phone_numbers'}:
            raise InvalidRequest('Unknown contact fields. Use name, role, company, address and phone_numbers.')
        if not isinstance(contact.get('name'),str) or not clean(contact['name']):
            raise InvalidRequest('Every contact person needs a name.')
        numbers=contact.get('phone_numbers',[])
        if not isinstance(numbers,list) or len(numbers)>20 or any(not isinstance(value,str) for value in numbers):
            raise InvalidRequest('Each contact needs a phone_numbers array of up to 20 mobile numbers.')
        cleaned.append({'name':clean(contact['name']),'role':clean(contact.get('role')),'company':clean(contact.get('company')),
                        'address':clean(contact.get('address')),'phone_numbers':list(dict.fromkeys(normalize_mobile(phone(value)) for value in numbers))})
    return cleaned


def normalize(raw):
    result={}
    for heading,value in raw.items():
        normalized=re.sub(r'[^a-z0-9]','',str(heading or '').casefold())
        canonical=NORMALIZED.get(normalized)
        if not canonical:
            raise InvalidRequest(f'Unknown column "{heading}". Use the client follow-up template.')
        if canonical in result:
            raise InvalidRequest(f'Duplicate column "{heading}".')
        result[canonical]=value
    if clean(result.get('CSV escaped fields')):
        try:
            escaped=json.loads(result['CSV escaped fields'])
        except (ValueError,TypeError):
            raise InvalidRequest('Invalid CSV literal-text metadata. Download a new export.')
        if not isinstance(escaped,list) or any(not isinstance(heading,str) or heading not in HEADERS for heading in escaped):
            raise InvalidRequest('Invalid CSV literal-text metadata.')
        for heading in escaped:
            value=result.get(heading,'')
            if isinstance(value,str) and value.startswith("'") and value[1:].lstrip().startswith(('=','+','-','@')):
                result[heading]=value[1:]
    return result


def choose_branch(scope,data,default_branch,customer=None):
    available=scope.branches.filter(status='Active')
    if clean(data.get('Branch ID')):
        branch=available.filter(pk=integer(data['Branch ID'],'Branch ID')).first()
    elif clean(data.get('Branch')):
        matches=list(available.filter(Q(name__iexact=clean(data['Branch']))|Q(code__iexact=clean(data['Branch']))))
        if len(matches)>1:
            raise InvalidRequest('Branch name is ambiguous. Use Branch ID.')
        branch=matches[0] if matches else None
    elif default_branch:
        branch=available.filter(pk=integer(default_branch,'default branch')).first()
    elif customer:
        branch=available.filter(pk=customer.branch_id).first()
    else:
        branch=available.filter(pk=scope.branch_id).first() or (available.first() if available.count()==1 else None)
    if not branch:
        raise InvalidRequest('Choose an active default branch or specify Branch/Branch ID for this row.')
    if clean(data.get('Branch')) and clean(data['Branch']).casefold() not in (branch.name.casefold(),branch.code.casefold()):
        raise InvalidRequest('Branch ID and Branch name do not match.')
    return branch


def import_row(scope,actor,raw,default_branch):
    data=normalize(raw); contacts=contacts_for(data)
    numbers=list(dict.fromkeys(number for person in contacts for number in person['phone_numbers']))
    action=clean(data.get('Action')).casefold() or 'create'
    if action not in ('create','update'):
        raise InvalidRequest('Action must be create or update.')
    current=None
    if action=='update':
        current=rows(scope).select_for_update().filter(pk=integer(data.get('Record ID'),'Record ID')).first()
        if not current:
            raise InvalidRequest('Record ID was not found in your accessible branches.')
        if not clean(data.get('Updated at')) or parse_datetime(clean(data['Updated at']))!=current.updated_at:
            raise InvalidRequest('Record changed after export. Export again before updating.')
    elif clean(data.get('Record ID')):
        raise InvalidRequest('Use Action=update with Record ID; leave Record ID empty when creating.')
    explicit_customer=bool(clean(data.get('Customer ID'))) or bool(current)
    customer=None
    if clean(data.get('Customer ID')):
        customer=Customer.objects.filter(organization=scope.organization,pk=integer(data['Customer ID'],'Customer ID')).first()
        if not customer:
            raise InvalidRequest('Customer ID was not found in this organization.')
    elif current:
        customer=current.customer
    elif numbers:
        identities=set(Customer.objects.filter(organization=scope.organization,mobile__in=numbers).values_list('pk',flat=True))
        for number in numbers:
            identities.update(CustomerContact.objects.filter(customer__organization=scope.organization,phone_numbers__icontains=number).values_list('customer_id',flat=True))
        if len(identities)>1:
            raise InvalidRequest('These phones belong to different clients. Specify Customer ID and an explicit contact mapping.')
        customer=Customer.objects.filter(pk=next(iter(identities))).first() if identities else None
    else:
        raise InvalidRequest('At least one valid Contact No is required, or specify an existing Customer ID.')
    company=clean(data.get('Company name')); address=clean(data.get('Address'))
    branch=choose_branch(scope,data,default_branch,customer)
    if customer:
        if customer.status!='Active':
            raise InvalidRequest('Customer is inactive. Activate the customer before importing.')
        if not scope.branches.filter(pk=customer.branch_id).exists():
            raise InvalidRequest('The customer belongs to another branch. Import through the customer branch or an organization manager.')
        known={parse_name(customer.name)[0].casefold(),*[name.casefold() for name in customer.contact_people.values_list('name',flat=True)]}
        if not explicit_customer and not any(contact['name'].casefold() in known for contact in contacts) and not (company and company.casefold() in (customer.company.casefold(),customer.name.casefold())):
            raise InvalidRequest('This phone already belongs to a different client/name. Correct the number or specify Customer ID to intentionally link this client. No customer was overwritten.')
    else:
        customer=Customer(organization=scope.organization,branch=branch,name=contacts[0]['name'],mobile=numbers[0],company=company,address=address,
                          customer_type='Business' if company else 'Homeowner')
        customer.full_clean(); customer.save()
    if current and (current.customer_id!=customer.pk or current.branch_id!=branch.pk):
        raise InvalidRequest('An existing client record cannot change its customer or branch.')
    remarks=clean(data.get('Remarks'))
    if not remarks:
        raise InvalidRequest('Remarks are required for a follow-up record.')
    followed_at=forms.DateTimeField(required=False).clean(clean(data.get('Follow-up date')))
    due=forms.DateTimeField(required=False).clean(clean(data.get('Next follow-up at')))
    followed_at=followed_at.astimezone(datetime_timezone.utc) if followed_at else None
    due=due.astimezone(datetime_timezone.utc) if due else None
    employee=None
    if clean(data.get('Assigned employee')) or clean(data.get('Assigned employee ID')):
        if not due:
            raise InvalidRequest('Assigned employee requires an explicit Next follow-up at date/time.')
        employee=resolve_employee(scope,branch,{'id':clean(data.get('Assigned employee ID')),'name':clean(data.get('Assigned employee'))})
    content={'customer':customer.pk,'company_name':company,'address':address,'client_status':clean(data.get('Status')),
             'project_type':clean(data.get('Type of Project')),'contacts':contacts,'remarks':remarks,
             'followed_at':followed_at.isoformat() if followed_at else None,'next_due_at':due.isoformat() if due else None,
             'next_action':clean(data.get('Next action')) or 'Call','priority':clean(data.get('Priority')) or 'Medium',
             'employee':employee.pk if employee else None}
    digest=hashlib.sha256(json.dumps(content,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    duplicate=ClientFollowUpRecord.objects.filter(organization=scope.organization,branch=branch,import_fingerprint=digest).first()
    if duplicate and (not current or duplicate.pk!=current.pk):
        if current:
            raise InvalidRequest('This update duplicates an existing client follow-up record.')
        return 'skipped'
    record=current or ClientFollowUpRecord(organization=scope.organization,branch=branch,customer=customer,created_by=actor)
    for field in ('company_name','address','client_status','project_type','contacts','remarks'):
        setattr(record,field,content[field])
    record.followed_at=followed_at; record.updated_by=actor; record.import_fingerprint=digest
    record.source_contact_text=clean(data.get('Contact Person'))
    record.source_phone_text=clean(data.get('Contact No'))
    record.source_reference=clean(data.get('Sno'))
    record.full_clean(); record.save()
    for person in contacts:
        contact=customer.contact_people.filter(name__iexact=person['name'],role__iexact=person['role'],company__iexact=person['company']).first()
        if not contact:
            contact=CustomerContact(customer=customer,**person)
        else:
            contact.phone_numbers=list(dict.fromkeys([*contact.phone_numbers,*person['phone_numbers']]))
            if not contact.address:
                contact.address=person['address']
        contact.full_clean(); contact.save()
    fields=[]
    for field,value in [('company',company),('address',address)]:
        if value and not getattr(customer,field):
            setattr(customer,field,value); fields.append(field)
    if fields:
        customer.full_clean(); customer.save(update_fields=[*fields,'updated_at'])
    if current and current.scheduled_follow_up_id:
        if due and due!=current.scheduled_follow_up.due_at:
            raise InvalidRequest('Change the existing next follow-up using the scheduled follow-up controls.')
    elif due:
        from .follow_up_api import ScheduleForm, save_schedule
        inquiry=Inquiry.objects.create(customer=customer,branch=branch,source='Other',requirements=remarks,
            interested_in=record.project_type,registered_by=actor,assigned_employee=employee,status='Follow-up / Negotiation',
            request_id=uuid.uuid4(),request_fingerprint=digest)
        schedule=ScheduleForm({'action':clean(data.get('Next action')) or 'Call','priority':clean(data.get('Priority')) or 'Medium',
            'due_at':due,'assigned_employee':employee.pk if employee else '', 'notes':remarks,
            'request_id':str(uuid.uuid4())},scope=scope,inquiry=inquiry)
        if not schedule.is_valid():
            raise InvalidRequest('; '.join(f'{key}: {" ".join(messages)}' for key,messages in schedule.errors.items()))
        record.scheduled_follow_up=save_schedule(schedule,inquiry,actor,digest); record.save(update_fields=['scheduled_follow_up'])
    inquiry=record.scheduled_follow_up.inquiry if record.scheduled_follow_up_id and not current else None
    CustomerActivity.objects.create(customer=customer,branch=branch,inquiry=inquiry,is_initial=bool(inquiry),recorded_by=actor,
        activity_type='Follow-up imported',notes=remarks,occurred_at=followed_at or timezone.now())
    return 'updated' if current else 'created'


@endpoint(['POST'])
def import_followups(request):
    request.scope.require_manager()
    upload=request.FILES.get('file')
    if not upload or upload.size>10*1024*1024:
        raise InvalidRequest('Choose a CSV or Excel file up to 10 MB.')
    try:
        records=tabular_rows(upload,strict=True)
        if not records or len(records)>5000:
            raise InvalidRequest('Upload between 1 and 5,000 client follow-up rows.')
        counts={'created':0,'updated':0,'skipped':0}; errors=[]
        with transaction.atomic():
            for number,raw in enumerate(records,2):
                number=getattr(raw,'source_row',number)
                try:
                    with transaction.atomic():
                        counts[import_row(request.scope,request.user,raw,request.POST.get('branch'))]+=1
                except (InvalidRequest,ValidationError) as error:
                    errors.append(f'Row {number}: '+(error.message if isinstance(error,InvalidRequest) else '; '.join(error.messages)))
                except Exception as error:
                    logging.getLogger(__name__).exception('Client follow-up import row %s failed',number)
                    raise ImportFailure([*errors,f'Row {number}: saving failed. All changes were rolled back.']) from error
            if errors:
                raise ImportFailure(errors)
    except ImportFailure as error:
        return JsonResponse({'error':'Import failed. All changes were rolled back, including customers, contacts and schedules.','row_errors':error.errors},status=400)
    except InvalidRequest:
        raise
    except Exception:
        logging.getLogger(__name__).exception('Client follow-up file could not be imported')
        return JsonResponse({'error':'Invalid spreadsheet. No changes were saved. Use the client follow-up template.'},status=400)
    return JsonResponse({**counts,'information':'Client notes were recorded. Construction status is preserved as client status. Next follow-ups are scheduled only when an explicit future date/time was supplied.'},status=201)


@endpoint(['GET'])
def export_followups(request):
    request.scope.require_manager()
    def export_row(record):
        schedule=record.scheduled_follow_up
        values={'Sno':record.source_reference,'Contact Person':record.source_contact_text,'Company name':record.company_name,
            'Contact No':record.source_phone_text,'Address':record.address,'Status':record.client_status,'Type of Project':record.project_type,
            'Remarks':record.remarks,'Customer ID':record.customer_id,'Branch ID':record.branch_id,'Branch':record.branch.name,
            'Follow-up date':record.followed_at.isoformat() if record.followed_at else '',
            'Next follow-up at':schedule.due_at.isoformat() if schedule else '',
            'Next action':schedule.action if schedule else '', 'Priority':schedule.priority if schedule else '',
            'Assigned employee':str(schedule.assigned_employee) if schedule and schedule.assigned_employee else '',
            'Assigned employee ID':schedule.assigned_employee_id if schedule else '',
            'Contact people (JSON)':json.dumps(record.contacts,ensure_ascii=False),'Action':'update',
            'Record ID':record.pk,'Updated at':record.updated_at.isoformat()}
        values['CSV escaped fields']=json.dumps([heading for heading,value in values.items() if str(value).lstrip().startswith(('=','+','-','@'))])
        return [values.get(heading,'') for heading in HEADERS]
    if request.GET.get('format') not in ('csv','xlsx'):
        raise InvalidRequest('Choose csv or xlsx.')
    values=[] if request.GET.get('template')=='1' else (export_row(record) for record in filtered(request))
    return export_response(request,'Client follow-up records',HEADERS,values)
