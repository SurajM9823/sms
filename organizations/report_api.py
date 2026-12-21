"""Reconciled server-side operational reporting; each dataset declares its date basis."""
from decimal import Decimal
from django.core.exceptions import PermissionDenied
from django.db.models import Q, Count, Sum, Prefetch
from django.http import JsonResponse
from django.utils import timezone
from .models import Customer, Inquiry, CustomerActivity, Sale, Project, WorkItem, WorkEvent, FollowUp, DailyReport, FieldReport, SmsMessage
from .workspace_api import endpoint, dates, filtered_branch, paginate, integer, InvalidRequest
from .workspace_exports import export_response
from . import work_api
from .visit_forms import people_text


def names(queryset):
    return ', '.join(str(row) for row in queryset)


def selections(row, field, fallback=None):
    values = list(getattr(row, field).all())
    return names(values) if values else str(fallback) if fallback else ''


def date_string(value):
    return value.isoformat() if value else ''


def bases(scope):
    branch = {'branch__in': scope.branches}
    activity = CustomerActivity.objects.filter(customer__organization=scope.organization, **branch)
    work = work_api.rows(scope)
    followups = FollowUp.objects.filter(inquiry__customer__organization=scope.organization, inquiry__branch__in=scope.branches)
    daily = DailyReport.objects.filter(**branch)
    field = FieldReport.objects.filter(**branch)
    if not scope.manage_employees:
        activity = activity.filter(Q(recorded_by=scope.user) | Q(work_item__assigned_employee__user=scope.user) | Q(work_item__assigned_employees__user=scope.user)).distinct()
        followups = followups.filter(Q(assigned_employee__user=scope.user) | Q(created_by=scope.user))
        daily = daily.filter(employee__user=scope.user)
        field = field.filter(employee__user=scope.user)
    return {
        'customers': Customer.objects.filter(organization=scope.organization, **branch),
        'inquiries': Inquiry.objects.filter(customer__organization=scope.organization, **branch),
        'sales': Sale.objects.filter(organization=scope.organization, is_voided=False, **branch),
        'projects': Project.objects.filter(organization=scope.organization, **branch),
        'work': work, 'visits': activity,
        'site-visits': activity.filter(activity_type__in=['Site visit', 'Measurement', 'Meeting']),
        'followups': followups, 'daily': daily, 'field': field,
        'sms': SmsMessage.objects.filter(organization=scope.organization),
    }


DATE_FIELDS = {'customers': 'created_at__date', 'inquiries': 'created_at__date', 'sales': 'date',
               'projects': 'created_at__date', 'work': 'due_at__date', 'visits': 'occurred_at__date',
               'employee-work': 'due_at__date', 'site-visits': 'occurred_at__date',
               'followups': 'due_at__date', 'daily': 'date', 'field': 'date', 'sms': 'created_at__date'}
DATE_LABELS = {'customers': 'Customer registration date', 'inquiries': 'Inquiry registration date', 'sales': 'Sale date',
               'projects': 'Project creation date', 'work': 'Task due date', 'visits': 'Actual interaction date',
               'employee-work': 'Task due date or work submission date',
               'site-visits': 'Actual visit/meeting date', 'followups': 'Follow-up due date',
               'daily': 'Report date', 'field': 'Report date', 'sms': 'Message creation date'}


def scoped_period(request, key, queryset):
    branch_field = 'inquiry__branch_id' if key == 'followups' else 'branch_id'
    return dates(request, filtered_branch(request, queryset, branch_field), DATE_FIELDS[key])


def summary(request, datasets):
    rows = {key: scoped_period(request, key, value) for key, value in datasets.items() if key != 'sms' or request.scope.has_permission('view_sms')}
    def distribution(key, field):
        return [{'label': row[field], 'count': row['count']} for row in rows[key].order_by().values(field).annotate(count=Count('pk', distinct=True))]
    now = timezone.now()
    sales = rows['sales'].aggregate(total=Sum('amount'), count=Count('pk'))
    stages = distribution('inquiries', 'status')
    won = sum(row['count'] for row in stages if row['label'] == 'Won')
    lost = sum(row['count'] for row in stages if row['label'] == 'Lost')
    result = {'customer_registrations': rows['customers'].count(), 'inquiries': rows['inquiries'].count(),
              'sales_count': sales['count'], 'sales_value': str(sales['total'] or Decimal('0.00')),
              'projects': rows['projects'].count(), 'work': rows['work'].count(), 'site_visits': rows['site-visits'].count(),
              'activities': rows['visits'].count(), 'followups': rows['followups'].count(),
              'overdue_work': rows['work'].filter(due_at__lt=now).exclude(status__in=['Submitted', 'Approved', 'Cancelled']).count(),
              'overdue_followups': rows['followups'].filter(status='Pending', due_at__lt=now).count(),
              'daily_reports': rows['daily'].count(), 'field_reports': rows['field'].count(),
              'conversion': {'won': won, 'lost': lost, 'rate': str(round(Decimal(won) * 100 / (won + lost), 2)) if won + lost else None},
              'distributions': {'Inquiry stages': stages, 'Project status': distribution('projects', 'status'),
                                'Work status': distribution('work', 'status'), 'Follow-up status': distribution('followups', 'status')},
              'project_estimates': [{'currency': row['currency'], 'value': str(row['total'] or 0)} for row in rows['projects'].order_by().values('currency').annotate(total=Sum('estimated_value'))]}
    if request.scope.has_permission('view_sms'):
        result['sms'] = rows['sms'].count()
        result['distributions']['SMS status'] = distribution('sms', 'status')
    return result, rows


def branch_records(request, rows):
    fields = {'customers': 'branch_id', 'inquiries': 'branch_id', 'sales': 'branch_id', 'projects': 'branch_id',
              'work': 'branch_id', 'site-visits': 'branch_id', 'followups': 'inquiry__branch_id', 'daily': 'branch_id', 'field': 'branch_id'}
    counts = {key: {r[field]: r['count'] for r in rows[key].order_by().values(field).annotate(count=Count('pk', distinct=True))} for key, field in fields.items()}
    values = {r['branch_id']: str(r['value'] or 0) for r in rows['sales'].order_by().values('branch_id').annotate(value=Sum('amount'))}
    branches = filtered_branch(request, request.scope.branches, 'pk')
    return [{'id': branch.pk, 'branch': branch.name, **{key: count.get(branch.pk, 0) for key, count in counts.items()}, 'sales_value': values.get(branch.pk, '0.00')} for branch in branches]


def dataset(request, section, base):
    """Columns and flat values come from one definition shared by table and export."""
    columns = []
    def cols(*pairs):
        columns.extend({'key': key, 'label': label} for key, label in pairs)
    common = [('customer', 'Customer'), ('mobile', 'Mobile'), ('branch', 'Branch')]
    if section == 'customers':
        cols(('name','Customer'),('mobile','Mobile'),('customer_type','Customer type'),('company','Company'),('email','Email'),('address','Address'),('delivery_address','Site / delivery address'),('branch','Branch'),('status','Status'),('notes','Notes'),('created','Registered'))
        base = base.select_related('branch')
        def record(r): return {'id':r.pk, **{key:getattr(r,key) for key in ['name','mobile','customer_type','company','email','address','delivery_address','status','notes']},'branch':r.branch.name,'created':date_string(r.created_at),'_url':f'/customers/{r.pk}'}
    elif section == 'inquiries':
        cols(*common,('requirements','Requirements'),('source','Source'),('employees','Employees'),('categories','Products / categories'),('status','Stage'),('estimated','Estimate NPR'),('next_date','Reference follow-up date'),('registered_by','Registered by'),('created','Registered'))
        base = base.select_related('customer','branch','registered_by','assigned_employee__user').prefetch_related('assigned_employees__user','categories')
        def record(r): return {'id':r.pk,'customer':r.customer.name,'mobile':r.customer.mobile,'branch':r.branch.name,'requirements':r.requirements,'source':r.source,'employees':selections(r,'assigned_employees',r.assigned_employee),'categories':names(r.categories.all()) or r.interested_in,'status':r.status,'estimated':str(r.estimated_value or ''),'next_date':date_string(r.next_follow_up),'registered_by':work_api.name(r.registered_by),'created':date_string(r.created_at),'_url':f'/customers/{r.customer_id}/inquiries'}
    elif section == 'sales':
        cols(*common,('reference','Reference'),('date','Sale date'),('amount','Sales NPR'),('subtotal','Subtotal NPR'),('discount','Discount NPR'),('items','Items / quantities / prices'),('bill_type','Bill type'),('employees','Employees'),('categories','Products / categories'),('project','Project'),('inquiry','Inquiry'),('notes','Notes'),('recorded_by','Recorded by'))
        base = base.select_related('customer','branch','project','employee__user','recorded_by').prefetch_related('employees__user','categories','items')
        def record(r): return {'id':r.pk,'customer':r.customer.name,'mobile':r.customer.mobile,'branch':r.branch.name,'reference':r.reference,'date':date_string(r.date),'amount':str(r.amount),'subtotal':str(r.subtotal) if r.is_inventory else '', 'discount':str(r.item_discount_total+r.bill_discount_amount) if r.is_inventory else '', 'items':'; '.join(f'{item.name}: {item.quantity} {item.unit}'+(f' @ NPR {item.unit_price}; net {item.line_total}' if item.product_id else '') for item in r.items.all()),'bill_type':'Inventory bill' if r.is_inventory else 'Historical summary','employees':selections(r,'employees',r.employee),'categories':names(r.categories.all()),'project':r.project.name if r.project else '', 'inquiry':str(r.inquiry_id or ''),'notes':r.notes,'recorded_by':work_api.name(r.recorded_by),'_url':f'/customers/{r.customer_id}/sales'}
    elif section == 'projects':
        from .project_api import custom_form_details, expected_items_text
        cols(('name','Project'),*common,('project_type','Type'),('phase','Phase'),('status','Status'),('employee','Employee'),('location','Site address'),('quantity','Expected quantity'),('unit','Unit'),('interested','Interested items'),('custom_form_data','Custom form data'),('estimate','Estimated value'),('currency','Currency'),('completion','Deadline'),('notes','Notes'))
        base = base.select_related('customer','branch','project_type','stage','assigned_employee__user')
        def record(r): return {'id':r.pk,'name':r.name,'customer':r.customer.name,'mobile':r.customer.mobile,'branch':r.branch.name,'project_type':r.project_type.name if r.project_type else '', 'phase':r.stage.name if r.stage else '', 'status':r.status,'employee':str(r.assigned_employee) if r.assigned_employee else '', 'location':r.site_address,'quantity':expected_items_text(r),'unit':r.quantity_unit,'interested':', '.join(r.interested_materials or []),'custom_form_data':custom_form_details(r),'estimate':str(r.estimated_value or ''),'currency':r.currency,'completion':date_string(r.expected_completion),'notes':r.notes,'_url':f'/projects/{r.pk}'}
    elif section in ('work', 'employee-work'):
        cols(('title','Task / issue'),*common,('project','Project'),('work_type','Work type'),('employees','Employees'),('categories','Products / categories'),('status','Status'),('priority','Priority'),('due','Due'),('submitted','Submitted at'),('actual','Actual visit/work'),('people','People met / phone'),('discussed','Discussed'),('location','Location'),('latitude','Latitude'),('longitude','Longitude'),('outcome','Outcome'),('next_action','Next action'),('next_date','Next date'),('files','Photos / documents'))
        base = base.prefetch_related(
            'attachments',
            Prefetch('events', queryset=WorkEvent.objects.filter(action='submit').only('pk', 'work_id', 'created_at').order_by('-created_at'), to_attr='submission_events'),
        )
        def record(r): return {'id':r.pk,'title':r.title,'customer':r.customer.name if r.customer_id else 'Internal task','mobile':r.customer.mobile if r.customer_id else '', 'branch':r.branch.name,'project':r.project.name if r.project else '', 'work_type':r.work_type,'employees':selections(r,'assigned_employees',r.assigned_employee),'categories':names(r.categories.all()),'status':r.status,'priority':r.priority,'due':date_string(r.due_at),'submitted':date_string(r.submission_events[0].created_at if r.submission_events else None),'actual':date_string(r.occurred_at),'people':people_text(r.met_contacts),'discussed':r.discussed,'location':r.location,'latitude':str(r.latitude) if r.latitude is not None else '', 'longitude':str(r.longitude) if r.longitude is not None else '', 'outcome':r.outcome,'next_action':r.next_action,'next_date':date_string(r.next_date),'files':', '.join(a.original_name for a in r.attachments.all()),'_url':f'/work/{r.pk}'}
    elif section in ('visits','site-visits'):
        cols(*common,('type','Activity'),('actual','Actual date'),('project','Project'),('employees','Employees / recorded by'),('categories','Products / categories'),('people','People met / phone'),('discussed','Discussed'),('location','Location'),('latitude','Latitude'),('longitude','Longitude'),('status','Review status'),('outcome','Outcome / notes'),('next_action','Next action'),('next_date','Next date'),('files','Photos / documents'))
        base = base.select_related('customer','branch','recorded_by','work_item__project','work_item__assigned_employee__user').prefetch_related('work_item__assigned_employees__user','work_item__categories','work_item__attachments')
        def record(r):
            work = getattr(r,'work_item',None)
            return {'id':r.pk,'customer':r.customer.name,'mobile':r.customer.mobile,'branch':r.branch.name,'type':r.activity_type,'actual':date_string(r.occurred_at),'project':work.project.name if work and work.project else '', 'employees':selections(work,'assigned_employees',work.assigned_employee) if work else work_api.name(r.recorded_by),'categories':names(work.categories.all()) if work else '', 'people':people_text(work.met_contacts) if work else '', 'discussed':work.discussed if work else r.notes,'location':work.location if work else '', 'latitude':str(work.latitude) if work and work.latitude is not None else '', 'longitude':str(work.longitude) if work and work.longitude is not None else '', 'status':work.status if work else 'Recorded activity','outcome':work.outcome if work else r.notes,'next_action':work.next_action if work else '', 'next_date':date_string(work.next_date) if work else '', 'files':', '.join(a.original_name for a in work.attachments.all()) if work else '', '_url':f'/work/{work.pk}' if work else f'/customers/{r.customer_id}/activities'}
    elif section == 'followups':
        cols(*common,('action','Action'),('due','Due'),('employee','Employee'),('priority','Priority'),('status','Status'),('outcome','Outcome'),('notes','Outcome notes'),('cancel_reason','Cancellation reason'))
        base = base.select_related('inquiry__customer','inquiry__branch','assigned_employee__user')
        def record(r): return {'id':r.pk,'customer':r.inquiry.customer.name,'mobile':r.inquiry.customer.mobile,'branch':r.inquiry.branch.name,'action':r.action,'due':date_string(r.due_at),'employee':str(r.assigned_employee) if r.assigned_employee else '', 'priority':r.priority,'status':r.status,'outcome':r.outcome,'notes':r.outcome_notes,'cancel_reason':r.cancellation_reason,'_url':f'/customers/{r.inquiry.customer_id}/followups'}
    elif section in ('daily','field'):
        cols(('employee','Employee'),('branch','Branch'),('date','Report date'))
        fields = [('work_completed','Work completed'),('work_pending','Work pending'),('remarks','Remarks')] if section=='daily' else [('customer_or_org','Customer / organization'),('location','Location'),('purpose','Purpose'),('work_details','Work details'),('outcome','Outcome'),('next_follow_up','Next date')]
        cols(*fields,('source_mode','Entry mode'),('linked_records','Linked records'))
        base = base.select_related('employee__user','branch').prefetch_related('evidence')
        def record(r): return {'id':r.pk,'employee':str(r.employee),'branch':r.branch.name,'date':date_string(r.date),**{key:date_string(getattr(r,key)) if key=='next_follow_up' else getattr(r,key) for key,_ in fields},'source_mode':r.source_mode,'linked_records':'\n'.join(f'{link.snapshot["title"]} | {link.snapshot["customer"]} | {link.snapshot["status"]}' for link in r.evidence.all()),'_url':f'/employees/{section}?report={r.pk}&date={r.date}'}
    elif section == 'sms':
        cols(('recipient','Mobile'),('recipient_name','Recipient'),('branch','Branch'),('trigger','Event'),('message','Message'),('status','Status'),('scheduled','Scheduled'),('processed','Processed'),('attempts','Attempts'),('detail','Provider result'))
        base = base.select_related('branch')
        def record(r): return {'id':r.pk,'recipient':r.recipient,'recipient_name':r.recipient_name,'branch':r.branch.name if r.branch else '', 'trigger':r.trigger,'message':r.message,'status':r.status,'scheduled':date_string(r.scheduled_at),'processed':date_string(r.processed_at),'attempts':r.attempts,'detail':r.detail,'_url':'/sms/history'}
    else: raise InvalidRequest('Choose a supported report section.')
    return base, record, columns


def apply_filters(request, section, queryset):
    mappings = {
        'customers': {'status':'status','type':'customer_type'},
        'inquiries': {'status':'status','type':'source','employee':'assigned_employees__pk','category':'categories__pk'},
        'sales': {'employee':'employees__pk','category':'categories__pk'},
        'projects': {'status':'status','type':'project_type__name','phase':'stage__name','employee':'assigned_employee_id'},
        'work': {'status':'status','type':'work_type','employee':'assigned_employees__pk','category':'categories__pk'},
        'employee-work': {'status':'status','type':'work_type','employee':'assigned_employees__pk','category':'categories__pk'},
        'visits': {'status':'work_item__status','type':'activity_type','employee':'recorded_by__employee__pk'},
        'site-visits': {'status':'work_item__status','type':'activity_type','employee':'work_item__assigned_employees__pk','category':'work_item__categories__pk'},
        'followups': {'status':'status','type':'action','employee':'assigned_employee_id'},
        'daily': {'employee':'employee_id'}, 'field': {'employee':'employee_id'}, 'sms': {'status':'status','type':'trigger'},
    }
    for key, field in mappings[section].items():
        value = request.GET.get(key)
        if value and value != 'all':
            if key in ('employee','category'): value = integer(value,key)
            if key=='employee' and section=='inquiries': queryset=queryset.filter(Q(assigned_employees__pk=value)|Q(assigned_employee_id=value))
            elif key=='employee' and section=='sales': queryset=queryset.filter(Q(employees__pk=value)|Q(employee_id=value))
            elif key=='employee' and section in ('work','employee-work'): queryset=queryset.filter(Q(assigned_employees__pk=value)|Q(assigned_employee_id=value))
            elif key=='employee' and section=='site-visits': queryset=queryset.filter(Q(work_item__assigned_employees__pk=value)|Q(work_item__assigned_employee_id=value)|Q(work_item__isnull=True,recorded_by__employee__pk=value))
            elif key=='status' and section in ('visits','site-visits') and value=='Recorded activity': queryset=queryset.filter(work_item__isnull=True)
            else: queryset=queryset.filter(**{field:value})
    q=request.GET.get('search','').strip()
    if q:
        fields = {'customers':['name','mobile','company','email','address','delivery_address','notes'],
                  'inquiries':['customer__name','customer__mobile','requirements','interested_in','categories__name'],
                  'sales':['customer__name','customer__mobile','reference','notes','categories__name'],
                  'projects':['name','customer__name','customer__mobile','site_address','notes'],
                  'work':['title','customer__name','customer__mobile','location','met_contacts','discussed','outcome'],
                  'employee-work':['title','customer__name','customer__mobile','location','met_contacts','discussed','outcome'],
                  'visits':['customer__name','customer__mobile','notes'], 'site-visits':['customer__name','customer__mobile','notes','work_item__met_contacts','work_item__discussed','work_item__location','work_item__outcome'],
                  'followups':['inquiry__customer__name','inquiry__customer__mobile','notes','outcome_notes'],
                  'daily':['employee__user__first_name','employee__user__last_name','work_completed','work_pending','remarks'],
                  'field':['employee__user__first_name','employee__user__last_name','customer_or_org','location','purpose','work_details','outcome'],
                  'sms':['recipient','recipient_name','message','detail']}[section]
        condition=Q()
        for field in fields: condition |= Q(**{field+'__icontains':q})
        queryset=queryset.filter(condition)
    return queryset.distinct()


def filter_options(section, queryset):
    fields = {'customers':('status','customer_type',None),'inquiries':('status','source',None),
              'sales':(None,None,None),'projects':('status','project_type__name','stage__name'),
              'work':('status','work_type',None),'employee-work':('status','work_type',None),'visits':('work_item__status','activity_type',None),
              'site-visits':('work_item__status','activity_type',None),'followups':('status','action',None),
              'daily':(None,None,None),'field':(None,None,None),'sms':('status','trigger',None)}
    result = {}
    for key, field in zip(['status','type','phase'], fields[section]):
        if field:
            values=list(queryset.order_by().values_list(field,flat=True).distinct())
            if key=='status' and section in ('visits','site-visits'): values=[value or 'Recorded activity' for value in values]
            result[key]=[{'id':value,'name':value} for value in values if value]
    return result


@endpoint(['GET'])
def reports(request):
    section=request.GET.get('section','overview')
    request.scope.require_permission('view_reports')
    datasets=bases(request.scope)
    if section=='sms': request.scope.require_permission('view_sms')
    # Validate dates even for an empty dataset/overview.
    totals, period_rows=summary(request,datasets)
    if section in ('overview','branchwise'):
        columns=[{'key':key,'label':label} for key,label in [('branch','Branch'),('customers','Customer registrations'),('inquiries','Inquiries'),('sales','Sales'),('sales_value','Sales NPR'),('projects','Projects'),('work','Work due'),('site-visits','Visits / meetings'),('followups','Follow-ups due'),('daily','Daily reports'),('field','Field reports')]]
        result=branch_records(request,period_rows)
        if request.GET.get('format'):
            return export_response(request,'Overall branch report',[c['label'] for c in columns],([row[c['key']] for c in columns] for row in result))
        return JsonResponse({'section':section,'summary':totals,'results':result,'columns':columns,'count':len(result),'page':1,'page_size':len(result) or 15,'total_pages':1,'date_basis':'Each module uses its own named date basis.','date_bases':DATE_LABELS})
    if section == 'employee-work':
        due_work = period_rows['work']
        submitted_work = dates(
            request,
            filtered_branch(request, datasets['work'], 'branch_id'),
            'events__created_at__date',
        ).filter(events__action='submit')
        population = (due_work | submitted_work).distinct()
        queryset = apply_filters(request, section, population)
        queryset, serialize, columns = dataset(request, 'work', queryset)
        submitted_ids = set(submitted_work.filter(
            pk__in=queryset.values('pk'),
        ).values_list('pk', flat=True))
        employee_queryset = filtered_branch(request, request.scope.employees.select_related('user'), 'user__branch_id')
        if not request.scope.manage_employees:
            employee_queryset = employee_queryset.filter(user=request.scope.user)
        if request.GET.get('employee') and request.GET['employee'] != 'all':
            employee_queryset = employee_queryset.filter(pk=integer(request.GET['employee'], 'employee'))
        employee_summary = {
            employee.pk: {
                'employee_id': employee.pk, 'employee': str(employee),
                'tasks': 0, 'visits': 0, 'submitted': 0, 'open': 0,
            }
            for employee in employee_queryset
        }
        for item in queryset:
            assigned = list(item.assigned_employees.all()) or [item.assigned_employee]
            for employee in assigned:
                if employee.pk not in employee_summary:
                    continue
                totals_for_employee = employee_summary[employee.pk]
                totals_for_employee['tasks'] += 1
                totals_for_employee['visits'] += item.work_type in ('Site visit', 'Measurement', 'Meeting')
                totals_for_employee['submitted'] += item.pk in submitted_ids
                totals_for_employee['open'] += item.status in ('Assigned', 'In Progress', 'Returned')
        if request.GET.get('format'):
            return export_response(
                request, 'Employee daily work report', [column['label'] for column in columns],
                ([serialize(item).get(column['key'], '') for column in columns] for item in queryset),
            )
        response = paginate(request, queryset, serialize)
        import json
        content = json.loads(response.content)
        content.update(
            section=section, columns=columns, date_basis=DATE_LABELS[section], summary=totals,
            filter_options=filter_options('employee-work', population),
            employee_summary=sorted(employee_summary.values(), key=lambda row: row['employee'].casefold()),
        )
        return JsonResponse(content)
    if section not in datasets: raise InvalidRequest('Choose a supported report section.')
    queryset=apply_filters(request,section,period_rows[section])
    queryset,serialize,columns=dataset(request,section,queryset)
    if request.GET.get('format'):
        return export_response(request,section+' report',[c['label'] for c in columns],([record.get(c['key'],'') for c in columns] for record in (serialize(row) for row in queryset)))
    response=paginate(request,queryset,serialize)
    import json
    content=json.loads(response.content)
    content.update(section=section,columns=columns,date_basis=DATE_LABELS[section],summary=totals,filter_options=filter_options(section,period_rows[section]))
    return JsonResponse(content)
