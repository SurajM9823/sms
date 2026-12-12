"""Date-based employee work evidence. Linking never creates a business activity."""
import json
from datetime import date
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.http import JsonResponse
from .models import WorkItem, CustomerActivity, ReportEvidence, EmployeeReportRevision, DailyReport
from .workspace_api import endpoint, integer, InvalidRequest
from .work_api import name

VISIT_TYPES=['Site visit','Measurement','Meeting']


def permitted_employees(scope):
    return scope.employees if scope.manage_employees else scope.employees.filter(user=scope.user)


def source_rows(scope,employee,day,kind,report=None):
    branch=report.branch_id if report else employee.user.branch_id
    works=WorkItem.objects.filter(organization=scope.organization,branch_id=branch).filter(
        Q(assigned_employees=employee)|Q(assigned_employees__isnull=True,assigned_employee=employee))
    actual=Q(occurred_at__date=day)|Q(activity__occurred_at__date=day)
    condition=actual if kind=='field' else actual|Q(due_at__date=day)|Q(events__created_at__date=day,events__actor=employee.user,events__action__in=['start','submit'])
    works=works.filter(condition).distinct().select_related('customer','branch','project','activity').prefetch_related('assigned_employees__user','attachments')
    # Prefer the work source when visible; retain the employee's own original
    # activity if the work was subsequently reassigned away from them.
    activities=CustomerActivity.objects.filter(customer__organization=scope.organization,branch_id=branch,recorded_by=employee.user,
        occurred_at__date=day).exclude(work_item__pk__in=works.values('pk')).select_related('customer','inquiry')
    if kind=='field': activities=activities.filter(activity_type__in=VISIT_TYPES)
    result=[]
    for work in works:
        people='; '.join(' · '.join(str(person.get(key,'')) for key in ['name','phone','role','company'] if person.get(key)) for person in work.met_contacts)
        result.append({'key':f'work:{work.pk}','kind':'work','id':work.pk,'title':work.title,'type':work.work_type,'customer':work.customer.name if work.customer_id else 'Internal task',
            'customer_id':work.customer_id,'activity_id':work.activity_id,'mobile':work.customer.mobile if work.customer_id else '', 'project':work.project.name if work.project else '',
            'project_id':work.project_id,'status':work.status,'date':(work.occurred_at or (work.activity.occurred_at if work.activity_id else work.due_at)).isoformat(),
            'date_basis':'Actual work/visit' if work.occurred_at or work.activity_id else 'Task due date',
            'location':work.location,'people':people,'discussed':work.discussed,'notes':work.instructions,'outcome':work.outcome,
            'next_action':work.next_action,'next_date':str(work.next_date or ''),'url':f'/work/{work.pk}',
            'files':[{'id':file.pk,'name':file.original_name,'url':f'/api/workspace/work/{work.pk}/attachments/{file.pk}/'} for file in work.attachments.all()]})
    for activity in activities:
        result.append({'key':f'activity:{activity.pk}','kind':'activity','id':activity.pk,'title':activity.activity_type,'type':activity.activity_type,
            'customer':activity.customer.name,'customer_id':activity.customer_id,'activity_id':activity.pk,'mobile':activity.customer.mobile,'project':'','project_id':None,
            'status':'Recorded activity','date':activity.occurred_at.isoformat(),'date_basis':'Actual interaction date',
            'location':'','people':'','discussed':activity.notes,'notes':'','outcome':'','next_action':'','next_date':'',
            'url':f'/customers/{activity.customer_id}/activities','files':[]})
    if kind=='field':
        used=ReportEvidence.objects.filter(field__isnull=False,employee=employee,report_date=day)
        if report:used=used.exclude(field=report)
        claimed={f'work:{work}' if work else f'activity:{activity}' for work,activity in used.values_list('work_id','activity_id')}
        recorded=set(used.exclude(recorded_activity__isnull=True).values_list('recorded_activity_id',flat=True))
        result=[item for item in result if item['key'] not in claimed and item.get('activity_id') not in recorded]
    return sorted(result,key=lambda item:(item['date'],item['key']))


def summaries(sources,kind):
    def line(row):
        details='\n'.join(value for value in [row['discussed'],row['outcome']] if value)
        return f'{row["title"]} · {row["customer"]} · {row["status"]}'+('\n'+details if details else '')
    if kind=='daily':
        done=[row for row in sources if row['kind']=='activity' or row['status'] in ('Submitted','Approved')]
        pending=[row for row in sources if row['kind']=='work' and row['status'] in ('Assigned','In Progress','Returned')]
        return {'work_completed':'\n\n'.join(line(row) for row in done),'work_pending':'\n\n'.join(line(row) for row in pending),'remarks':''}
    def unique(key):return ', '.join(dict.fromkeys(row[key] for row in sources if row[key]))[:200]
    next_dates=sorted(row['next_date'] for row in sources if row['next_date'])
    return {'customer_or_org':unique('customer'),'location':unique('location'),'purpose':unique('type'),
        'work_details':'\n\n'.join(line(row)+('\nPeople met: '+row['people'] if row['people'] else '') for row in sources),
        'outcome':'\n'.join(dict.fromkeys(row['outcome'] for row in sources if row['outcome'])),
        'next_follow_up':next_dates[0] if next_dates else ''}


@endpoint(['GET'])
def preview(request,kind):
    if kind not in ('daily','field'):raise InvalidRequest('Choose daily or field report.')
    employee=get_object_or_404(permitted_employees(request.scope),pk=integer(request.GET.get('employee'),'employee'))
    try:day=date.fromisoformat(request.GET.get('date',''))
    except ValueError:raise InvalidRequest('Choose a valid report date.')
    existing=None
    if request.GET.get('report'):
        from .workspace_api import report_config
        model,_,_=report_config(kind)
        report=get_object_or_404(model,pk=integer(request.GET['report'],'report'),branch__in=request.scope.branches,employee=employee)
        existing=report
    sources=source_rows(request.scope,employee,day,kind,existing)
    if existing and existing.date==day:
        known={source['key'] for source in sources}
        for link in existing.evidence.all():
            if link.snapshot['key'] in known:continue
            if link.recorded_activity_id:
                sources=[source for source in sources if source.get('activity_id')!=link.recorded_activity_id]
            sources.append(link.snapshot)
    selected=sources
    if request.GET.get('source_keys'):
        try:keys=json.loads(request.GET['source_keys'])
        except ValueError:raise InvalidRequest('Choose valid work records.')
        if not isinstance(keys,list) or any(not isinstance(key,str) for key in keys):raise InvalidRequest('Choose valid work records.')
        selected=[source for source in sources if source['key'] in keys]
    return JsonResponse({'results':sources,'count':len(sources),'summary':summaries(selected,kind)})


def prepare(scope,kind,data,existing=None):
    mode=data.get('source_mode',existing.source_mode if existing else 'manual')
    if mode not in ('manual','auto','selected'):raise InvalidRequest('Choose manual, automatic or selected source mode.')
    if mode=='manual':return dict(data),[],mode
    employee=get_object_or_404(permitted_employees(scope),pk=integer(data.get('employee'),'employee'))
    try:day=date.fromisoformat(str(data.get('date')))
    except ValueError:raise InvalidRequest('Choose a valid report date.')
    candidates=source_rows(scope,employee,day,kind,existing)
    if mode=='selected':
        keys=data.get('source_keys')
        if not isinstance(keys,list) or any(not isinstance(key,str) for key in keys) or len(keys)!=len(set(keys)):raise InvalidRequest('Choose valid work records.')
        allowed={source['key']:source for source in candidates}
        # Existing snapshots can remain linked if a source was later reassigned.
        if existing and existing.employee_id==employee.pk and existing.date==day:
            for link in existing.evidence.all():allowed.setdefault(link.snapshot['key'],link.snapshot)
        if set(keys)-allowed.keys():raise InvalidRequest('A selected source is unavailable or belongs to another employee/date.')
        candidates=[allowed[key] for key in keys]
    if not candidates:raise InvalidRequest('No matching recorded work. Choose manual entry or another date.')
    recorded=[source['activity_id'] for source in candidates if source.get('activity_id')]
    if len(recorded)!=len(set(recorded)):raise InvalidRequest('Choose each recorded activity only once.')
    generated=summaries(candidates,kind)
    prepared=dict(data)
    for key,value in generated.items():
        if prepared.get(key) in (None,''):prepared[key]=value
    return prepared,candidates,mode


def save_links(report,sources,kind):
    report.evidence.all().delete()
    getattr(report,'_prefetched_objects_cache',{}).pop('evidence',None)
    ReportEvidence.objects.bulk_create([ReportEvidence(employee=report.employee,report_date=report.date,recorded_activity_id=source.get('activity_id'),**{kind:report,source['kind']+'_id':source['id'],'snapshot':source}) for source in sources])


def save_history(report,kind,actor,reason=''):
    from .workspace_api import report_data
    data=json.loads(json.dumps(report_data(report),default=str))
    EmployeeReportRevision.objects.create(**{kind:report,'data':data,'actor':actor,'reason':reason})
